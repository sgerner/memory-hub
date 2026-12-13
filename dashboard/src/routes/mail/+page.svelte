<script lang="ts">
	import { enhance } from '$app/forms';
	import { fade, fly } from 'svelte/transition';
	import {
		firstPageHref,
		mailHref,
		nextPageHref,
		replyHrefForMessage,
		type MailPageParams
	} from '$lib/mail';

	let { data, form } = $props();

	type FormResult = {
		operation?: string;
		message?: string;
		error?: boolean;
		status?: string | null;
		action_id?: string | null;
		draft?: { draft_id: string | null; version: string | null; account: string } | null;
		preview?: { to: string; subject: string; body: string; version: string; draft_id: string } | null;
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
	const makeEnhancer = (action: string) => {
		return () => {
			pendingAction = action;
			return async ({ update }: { update: () => Promise<void> }) => {
				try { await update(); } finally { pendingAction = null; }
			};
		};
	};
	const busy = (action: string) => pendingAction === action;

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
	const preview = $derived(result?.preview ?? data.preview ?? null);
	const previewAccount = $derived(result?.previewAccount ?? data.account ?? '');
	const savedDraft = $derived(result?.operation === 'draft' && !result.error ? result.draft : null);

	// Compose values: freshly submitted (failed) values win, then a loaded
	// preview, then URL/load prefill (reply links and pasted draft IDs).
	const composeTo = $derived(result?.values?.to ?? preview?.to ?? data.compose.to);
	const composeSubject = $derived(result?.values?.subject ?? preview?.subject ?? data.compose.subject);
	const composeBody = $derived(result?.values?.body ?? preview?.body ?? data.compose.body);
	const composeReplyToId = $derived(result?.values?.reply_to_id ?? data.compose.reply_to_id);
	const composeDraftId = $derived(
		result?.values?.draft_id ?? savedDraft?.draft_id ?? preview?.draft_id ?? data.compose.draft_id
	);
	const composeAccount = $derived(result?.values?.account ?? data.account ?? '');
	const previewDraftId = $derived(savedDraft?.draft_id ?? preview?.draft_id ?? data.compose.draft_id ?? '');
	const previewFormAccount = $derived(result?.values?.account ?? data.account ?? '');

	const hasSeen = (flags: string[]) => flags.includes('seen');
	const hasFlagged = (flags: string[]) => flags.includes('flagged');

	const historyStatusClass = (status: string) =>
		status === 'completed' || status === 'success' || status === 'done' || status === 'sent'
			? 'active'
			: status === 'failed' || status === 'error'
				? 'forgotten'
				: 'archived';
</script>

<svelte:head>
	<title>Mail · Memory Hub</title>
	<meta name="description" content="Live mailbox: browse, archive, move, flag, draft, preview and send." />
	<meta name="robots" content="noindex" />
</svelte:head>

<main id="main-content" tabindex="-1" class="shell pb-24 pt-8 md:pt-12 scroll-mt-24 outline-none">
	<header class="mail-header">
		<div class="min-w-0">
			<p class="section-label mb-3">Mailbox</p>
			<h1 class="mail-title">Mail</h1>
			<p class="mail-intro">
				Live messages from the selected account. Indexed messages link to the reader and can be
				archived, moved, flagged, or replied to. Messages that are not indexed yet are read-only.
				Saving a draft never sends it — sending takes a preview plus an explicit confirmation below.
			</p>
		</div>
		<a class="ghost-btn mail-home-link" href="/">← back to overview</a>
	</header>

	{#if data.backendError}
		<div class="mail-alert error" role="alert" transition:fade>
			<span class="opacity-60 mr-2" aria-hidden="true">!</span>{data.backendError}
		</div>
	{/if}
	{#if result?.message}
		<div
			class="mail-alert {result.error ? 'error' : 'success'}"
			role={result.error ? 'alert' : 'status'}
			aria-live="polite"
			transition:fade
		>
			<span class="opacity-60 mr-2" aria-hidden="true">{result.error ? '!' : '→'}</span>{result.message}
			{#if result.status}<span class="mail-alert-meta">status: {result.status}</span>{/if}
			{#if result.action_id}<span class="mail-alert-meta">action: {result.action_id}</span>{/if}
		</div>
	{/if}

	<!-- Account / folder / page-size controls (plain GET: resets paging) -->
	<form method="GET" action="/mail" class="mail-controls" aria-label="Mailbox filters">
		<div class="mail-control">
			<label class="field-label" for="mail-account">Account</label>
			<select id="mail-account" class="field-select" name="account" disabled={data.accounts.length === 0}>
				{#if data.accounts.length === 0}
					<option value="">No accounts available</option>
				{:else}
					{#each data.accounts as account}
						<option value={account} selected={account === data.account}>{account}</option>
					{/each}
				{/if}
			</select>
		</div>
		<div class="mail-control">
			<label class="field-label" for="mail-folder">Folder</label>
			<input
				id="mail-folder"
				class="field-input"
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
		<div class="mail-control mail-control-narrow">
			<label class="field-label" for="mail-limit">Per page</label>
			<select id="mail-limit" class="field-select" name="limit">
				{#each [10, 20, 50] as size}
					<option value={size} selected={size === data.limit}>{size}</option>
				{/each}
			</select>
		</div>
		<button class="btn-primary mail-apply" type="submit" disabled={data.accounts.length === 0}>apply</button>
	</form>

	<!-- Inbox -->
	<section aria-labelledby="inbox-heading" class="mail-section">
		<div class="flex flex-wrap items-baseline justify-between gap-2 mb-2">
			<h2 id="inbox-heading" class="section-label">
				{data.folder}{#if data.account}<span class="mail-heading-sub"> · {data.account}</span>{/if}
			</h2>
			<p class="font-mono text-[0.65rem] text-surface-400" aria-live="polite">
				{#if data.messages.length}
					{data.messages.length} message{data.messages.length === 1 ? '' : 's'} shown
				{:else}
					No messages
				{/if}
			</p>
		</div>

		{#if !data.account}
			<p class="font-mono text-sm text-subtle py-10 text-center">
				No mail accounts are available right now. Check back once an account is configured.
			</p>
		{:else if data.messages.length === 0}
			<p class="font-mono text-sm text-subtle py-10 text-center">
				Nothing in {data.folder} on this page{#if data.before_uid} — go back to the newest messages{/if}.
			</p>
		{:else}
			<div>
				{#each data.messages as message, index (index)}
					{@const key = String(message.memory_id ?? message.uid)}
					<article class="mail-message" transition:fly={{ y: 8, duration: 160 }} aria-label={message.subject}>
						<div class="flex flex-wrap items-baseline gap-x-3 gap-y-1 mb-1.5">
							{#if message.href}
								<a class="mail-subject" href={message.href}>{message.subject}</a>
							{:else}
								<span class="mail-subject">{message.subject}</span>
							{/if}
							{#if hasSeen(message.flags)}
								<span class="status-pill active">seen</span>
							{/if}
							{#if hasFlagged(message.flags)}
								<span class="status-pill archived">flagged</span>
							{/if}
							{#if !message.isIndexed}
								<span class="status-pill archived" title="This live message is not indexed yet, so mailbox actions are unavailable.">not indexed · read-only</span>
							{/if}
						</div>

						<p class="mail-meta">
							{#if message.sender}<span>from: {message.sender}</span>{/if}
							{#if message.dateLabel}
								<time datetime={message.date ?? undefined}>{message.dateLabel}</time>
							{/if}
							{#if message.uid !== null}<span>UID {message.uid}</span>{/if}
						</p>
						{#if message.memory_id}
							<p class="font-mono text-[0.62rem] text-surface-500 break-all">memory: {message.memory_id}</p>
						{/if}

						{#if message.isIndexed && message.memory_id}
							<div class="mail-actions">
								<a class="ghost-btn mail-btn" href={message.href}>read message</a>
								{#if replyHrefForMessage(message, pageParams)}
									<a class="ghost-btn mail-btn" href={replyHrefForMessage(message, pageParams)}>reply</a>
								{/if}

								<form
									method="POST"
									action="?/archive"
									use:enhance={makeEnhancer(`archive-${key}`)}
									class="mail-inline-form"
								>
									<input type="hidden" name="account" value={data.account} />
									<input type="hidden" name="request_id" value={`${data.nonce}-archive-${key}`} />
									<input type="hidden" name="memory_id" value={message.memory_id} />
									<button
										class="ghost-btn warn mail-btn"
										type="submit"
										disabled={busy(`archive-${key}`)}
										aria-label={`Archive: ${message.subject}`}
									>
										{busy(`archive-${key}`) ? '…' : 'archive'}
									</button>
								</form>

								<form
									method="POST"
									action="?/flag"
									use:enhance={makeEnhancer(`flag-seen-${key}`)}
									class="mail-inline-form"
								>
									<input type="hidden" name="account" value={data.account} />
									<input type="hidden" name="request_id" value={`${data.nonce}-seen-${key}`} />
									<input type="hidden" name="memory_id" value={message.memory_id} />
									<input type="hidden" name="flag" value="seen" />
									<input type="hidden" name="enabled" value={String(!hasSeen(message.flags))} />
									<button
										class="ghost-btn mail-btn"
										type="submit"
										disabled={busy(`flag-seen-${key}`)}
										aria-pressed={hasSeen(message.flags)}
										aria-label={`${hasSeen(message.flags) ? 'Mark unseen' : 'Mark seen'}: ${message.subject}`}
									>
										{busy(`flag-seen-${key}`) ? '…' : hasSeen(message.flags) ? 'mark unseen' : 'mark seen'}
									</button>
								</form>

								<form
									method="POST"
									action="?/flag"
									use:enhance={makeEnhancer(`flag-flagged-${key}`)}
									class="mail-inline-form"
								>
									<input type="hidden" name="account" value={data.account} />
									<input type="hidden" name="request_id" value={`${data.nonce}-flagged-${key}`} />
									<input type="hidden" name="memory_id" value={message.memory_id} />
									<input type="hidden" name="flag" value="flagged" />
									<input type="hidden" name="enabled" value={String(!hasFlagged(message.flags))} />
									<button
										class="ghost-btn mail-btn"
										type="submit"
										disabled={busy(`flag-flagged-${key}`)}
										aria-pressed={hasFlagged(message.flags)}
										aria-label={`${hasFlagged(message.flags) ? 'Remove flag' : 'Flag'}: ${message.subject}`}
									>
										{busy(`flag-flagged-${key}`) ? '…' : hasFlagged(message.flags) ? 'unflag' : 'flag'}
									</button>
								</form>

								<form
									method="POST"
									action="?/move"
									use:enhance={makeEnhancer(`move-${key}`)}
									class="mail-inline-form mail-move-form"
								>
									<input type="hidden" name="account" value={data.account} />
									<input type="hidden" name="request_id" value={`${data.nonce}-move-${key}`} />
									<input type="hidden" name="memory_id" value={message.memory_id} />
									<label class="sr-only" for={`move-folder-${key}`}>Destination folder for {message.subject}</label>
									<input
										id={`move-folder-${key}`}
										class="field-input mail-move-input"
										type="text"
										name="folder"
										placeholder="Folder, e.g. Archive"
										required
										autocomplete="off"
									/>
									<button
										class="ghost-btn mail-btn"
										type="submit"
										disabled={busy(`move-${key}`)}
										aria-label={`Move to another folder: ${message.subject}`}
									>
										{busy(`move-${key}`) ? '…' : 'move'}
									</button>
								</form>
							</div>
						{:else}
							<p class="mail-readonly-note" role="note">
								Live message — not indexed yet, so it is temporarily read-only.
							</p>
						{/if}
					</article>
				{/each}
			</div>
		{/if}

		{#if newestHref || olderHref}
			<nav class="mail-pager" aria-label="Inbox pages">
				{#if newestHref}
					<a class="ghost-btn mail-btn" href={newestHref} rel="prev">← newest messages</a>
				{:else}
					<button type="button" class="ghost-btn mail-btn is-disabled" disabled>← newest messages</button>
				{/if}
				<span class="font-mono text-[0.62rem] text-surface-400">
					{data.before_uid ? 'Older page' : 'Newest page'}
				</span>
				{#if olderHref}
					<a class="ghost-btn mail-btn" href={olderHref} rel="next">older messages →</a>
				{:else}
					<button type="button" class="ghost-btn mail-btn is-disabled" disabled>older messages →</button>
				{/if}
			</nav>
		{/if}
	</section>

	<!-- Compose / reply / edit draft -->
	<section id="compose" aria-labelledby="compose-heading" class="mail-section">
		<h2 id="compose-heading" class="section-label mb-2">Compose, reply, or edit a draft</h2>
		<p class="mail-section-hint">
			Saving only creates or updates a draft. Paste a draft ID from an agent in “Edit draft ID” to
			continue editing it here, or choose <em class="not-italic">reply</em> on a message above.
		</p>

		{#if savedDraft?.draft_id}
			<div class="mail-alert success" role="status">
				<span class="opacity-60 mr-2" aria-hidden="true">→</span>Draft saved.
				<span class="mail-alert-meta">draft: {savedDraft.draft_id}</span>
				{#if savedDraft.version}<span class="mail-alert-meta">version: {savedDraft.version}</span>{/if}
				<span class="mail-alert-meta">preview it below before sending</span>
			</div>
		{/if}

		<form method="POST" action="?/draft" use:enhance={makeEnhancer('draft')} class="mail-form" aria-busy={busy('draft')}>
				<input type="hidden" name="request_id" value={`${data.nonce}-draft`} />
			<div class="mail-form-grid">
				<div>
					<label class="field-label" for="draft-account">Account</label>
					<select id="draft-account" class="field-select" name="account" required disabled={data.accounts.length === 0}>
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
					<label class="field-label" for="draft-to">To (one address)</label>
					<input id="draft-to" class="field-input" type="email" name="to" value={composeTo} required autocomplete="off" placeholder="name@example.com" />
				</div>
			</div>

			<div>
				<label class="field-label" for="draft-subject">Subject</label>
				<input id="draft-subject" class="field-input" type="text" name="subject" value={composeSubject} required autocomplete="off" />
			</div>

			<div>
				<label class="field-label" for="draft-body">Body</label>
				<textarea id="draft-body" class="field-input mail-body" name="body" rows="8" required>{composeBody}</textarea>
			</div>

			<div class="mail-form-grid">
				<div>
					<label class="field-label" for="draft-reply-to">Reply to message ID (optional)</label>
					<input id="draft-reply-to" class="field-input" type="text" name="reply_to_id" value={composeReplyToId} autocomplete="off" aria-describedby="draft-reply-hint" />
					<p id="draft-reply-hint" class="mail-hint">Filled in when you choose reply on an indexed message.</p>
				</div>
				<div>
					<label class="field-label" for="draft-id">Edit draft ID (optional)</label>
					<input id="draft-id" class="field-input" type="text" name="draft_id" value={composeDraftId} autocomplete="off" aria-describedby="draft-id-hint" placeholder="Paste a draft ID from an agent" />
					<p id="draft-id-hint" class="mail-hint">Leave empty for a new draft.</p>
				</div>
			</div>

			<button class="btn-primary" type="submit" disabled={busy('draft') || data.accounts.length === 0}>
				{busy('draft') ? 'saving…' : 'save draft'}
			</button>
		</form>
	</section>

	<!-- Preview + explicitly confirmed send -->
	<section aria-labelledby="preview-heading" class="mail-section">
		<h2 id="preview-heading" class="section-label mb-2">Preview &amp; send</h2>
		<p class="mail-section-hint">
			Preview shows the exact saved draft and its version. Sending requires ticking the confirmation
			below — a draft is never sent by saving or previewing it.
		</p>

		<form method="POST" action="?/preview" use:enhance={makeEnhancer('preview')} class="mail-preview-form" aria-busy={busy('preview')}>
			<div class="mail-control">
				<label class="field-label" for="preview-account">Account</label>
				<select id="preview-account" class="field-select" name="account" required disabled={data.accounts.length === 0}>
					{#if data.accounts.length === 0}
						<option value="">No accounts available</option>
					{:else}
						{#each data.accounts as account}
							<option value={account} selected={account === previewFormAccount}>{account}</option>
						{/each}
					{/if}
				</select>
			</div>
			<div class="mail-control mail-control-grow">
				<label class="field-label" for="preview-draft-id">Draft ID</label>
				<input id="preview-draft-id" class="field-input" type="text" name="draft_id" value={previewDraftId} required autocomplete="off" placeholder="Paste a draft ID" />
			</div>
			<button class="ghost-btn mail-btn mail-preview-btn" type="submit" disabled={busy('preview') || data.accounts.length === 0}>
				{busy('preview') ? 'loading…' : 'preview draft'}
			</button>
		</form>

		{#if data.previewError}
			<p class="mail-readonly-note" role="note">Draft preview is unavailable: {data.previewError}</p>
		{/if}

		{#if preview}
			<section class="mail-preview-card" aria-labelledby="preview-card-heading">
				<h3 id="preview-card-heading" class="section-label mb-3">Draft preview</h3>
				<dl class="mail-preview-list">
					<div><dt>To</dt><dd>{preview.to || '—'}</dd></div>
					<div><dt>Subject</dt><dd>{preview.subject || '(no subject)'}</dd></div>
					<div><dt>Draft ID</dt><dd class="break-all">{preview.draft_id}</dd></div>
					<div><dt>Version</dt><dd>{preview.version || '—'}</dd></div>
				</dl>
				<p id="preview-body-label" class="mail-preview-body-label">Body</p>
				<!-- svelte-ignore a11y_no_noninteractive_tabindex -->
				<pre class="mail-preview-body" tabindex="0" role="region" aria-labelledby="preview-body-label">{preview.body || '(empty)'}</pre>

				<form method="POST" action="?/send" use:enhance={makeEnhancer('send')} class="mail-send-form" aria-busy={busy('send')}>
				<input type="hidden" name="request_id" value={`${data.nonce}-send`} />
					<input type="hidden" name="account" value={previewAccount} />
					<input type="hidden" name="draft_id" value={preview.draft_id} />
					<input type="hidden" name="version" value={preview.version} />
					<label class="mail-confirm" for="confirm-send">
						<input id="confirm-send" type="checkbox" name="confirm_send" required />
						<span>I have previewed this exact draft version and I confirm I want to send it now.</span>
					</label>
					<button class="btn-primary mail-send-btn" type="submit" disabled={busy('send') || !preview.version}>
						{busy('send') ? 'sending…' : 'confirm and send'}
					</button>
					{#if !preview.version}
						<p class="mail-hint">This preview has no version, so it cannot be sent.</p>
					{/if}
				</form>
			</section>
		{/if}
	</section>

	<!-- History / undo -->
	<section aria-labelledby="history-heading" class="mail-section">
		<h2 id="history-heading" class="section-label mb-4">
			History{#if data.account}<span class="mail-heading-sub"> · {data.account}</span>{/if}
		</h2>

		{#if data.history.length === 0}
			<p class="font-mono text-sm text-subtle py-6">No mailbox actions recorded for this account yet.</p>
		{:else}
			<ol class="mail-history">
				{#each data.history as item (item.action_id)}
					<li class="mail-history-row">
						<div class="min-w-0">
							<div class="flex flex-wrap items-center gap-2">
								<span class="status-pill {historyStatusClass(item.status)}">{item.status}</span>
								<span class="font-mono text-[0.72rem] text-surface-200 font-semibold">{item.action}</span>
								{#if item.account}<span class="font-mono text-[0.65rem] text-surface-400">{item.account}</span>{/if}
								{#if item.actor}<span class="text-xs">{item.actor}</span>{/if}
								{#if item.draft_id}
									<a class="mail-subject" href={mailHref({ account: item.account, draft_id: item.draft_id })}>Review draft</a>
								{/if}
								{#if item.memory_id}
									<a class="mail-subject" href={'/memories/emails/' + encodeURIComponent(item.memory_id)}>View message</a>
								{/if}
								{#if item.createdLabel}
									<time class="font-mono text-[0.62rem] text-surface-500" datetime={item.created_at ?? undefined}>{item.createdLabel}</time>
								{/if}
							</div>
							<p class="font-mono text-[0.62rem] text-surface-500 break-all mt-1" title={item.action_id}>
								action: {item.action_id}
							</p>
						</div>
						{#if item.undoable}
							<form method="POST" action="?/undo" use:enhance={makeEnhancer(`undo-${item.action_id}`)} class="shrink-0">
				<input type="hidden" name="request_id" value={`${data.nonce}-undo-${item.action_id}`} />
								<input type="hidden" name="account" value={item.account || data.account || ''} />
								<input type="hidden" name="action_id" value={item.action_id} />
								<button
									class="ghost-btn restore mail-btn"
									type="submit"
									disabled={busy(`undo-${item.action_id}`)}
									aria-label={`Undo ${item.action} action ${item.action_id}`}
								>
									{busy(`undo-${item.action_id}`) ? '…' : 'undo'}
								</button>
							</form>
						{:else}
							<span class="font-mono text-[0.62rem] text-surface-500">not undoable</span>
						{/if}
					</li>
				{/each}
			</ol>
		{/if}
	</section>
</main>

<style>
	.mail-header { display: flex; flex-direction: column; gap: 1rem; padding-bottom: 1.5rem; border-bottom: 1px solid var(--border); margin-bottom: 1.5rem; }
	@media (min-width: 48rem) { .mail-header { flex-direction: row; align-items: flex-start; justify-content: space-between; } }
	.mail-title { font-size: clamp(1.75rem, 4vw, 2.5rem); font-weight: 700; line-height: 1.15; }
	.mail-intro { color: var(--color-surface-300); font-size: 0.95rem; line-height: 1.6; max-width: 44rem; margin-top: 0.5rem; }
	.mail-home-link { display: inline-flex; align-items: center; text-decoration: none; min-height: 2rem; flex-shrink: 0; }
	.mail-alert { font-family: var(--font-mono); font-size: 0.75rem; padding: 0.75rem 1rem; margin-bottom: 1rem; border: 1px solid; display: flex; flex-wrap: wrap; align-items: baseline; gap: 0.25rem 0.75rem; }
	.mail-alert.error { color: var(--color-error-300); border-color: color-mix(in srgb, var(--color-error-400) 30%, transparent); background: color-mix(in srgb, var(--color-error-900) 30%, transparent); }
	.mail-alert.success { color: var(--color-primary-200); border-color: color-mix(in srgb, var(--color-primary-400) 30%, transparent); background: color-mix(in srgb, var(--color-primary-900) 20%, transparent); }
	.mail-alert-meta { color: var(--color-surface-400); font-size: 0.65rem; overflow-wrap: anywhere; }
	.mail-controls { display: flex; flex-wrap: wrap; align-items: flex-end; gap: 1rem; border: 1px solid var(--border); background: rgba(255,255,255,0.02); padding: 1rem 1.25rem; margin-bottom: 2.5rem; }
	.mail-control { flex: 1 1 12rem; min-width: 0; }
	.mail-control-grow { flex-grow: 2; }
	.mail-control-narrow { flex: 0 1 7rem; }
	.mail-apply { min-height: 2.5rem; }
	.mail-section { margin-top: 3rem; border-top: 1px solid var(--border-dim); padding-top: 1.75rem; }
	.mail-section:first-of-type { margin-top: 0; }
	.mail-heading-sub { color: var(--color-surface-400); letter-spacing: 0.12em; }
	.mail-section-hint { color: var(--color-surface-400); font-size: 0.85rem; line-height: 1.6; max-width: 44rem; margin-bottom: 1.25rem; }
	.mail-message { border-top: 1px solid var(--border-dim); padding: 1.25rem 0; }
	.mail-message:hover { background: rgba(255,255,255,0.015); margin-inline: -1.5rem; padding-inline: 1.5rem; }
	.mail-subject { font-weight: 600; color: var(--color-surface-50); text-decoration: none; overflow-wrap: anywhere; }
	a.mail-subject:hover { text-decoration: underline; text-underline-offset: 3px; }
	a.mail-subject:focus-visible { outline: 2px solid var(--color-primary-300); outline-offset: 2px; }
	.mail-meta { display: flex; flex-wrap: wrap; gap: 0.25rem 1rem; font-family: var(--font-mono); font-size: 0.68rem; color: var(--color-surface-400); margin-bottom: 0.35rem; overflow-wrap: anywhere; }
	.mail-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 0.5rem; margin-top: 0.85rem; }
	.mail-btn { display: inline-flex; align-items: center; text-decoration: none; min-height: 2rem; }
	.mail-btn.is-disabled { opacity: 0.45; cursor: not-allowed; pointer-events: none; }
	.mail-inline-form { display: inline-flex; align-items: center; }
	.mail-move-form { gap: 0.4rem; flex-wrap: wrap; }
	.mail-move-input { width: 11rem; padding: 0.35rem 0.55rem; font-size: 0.75rem; }
	.mail-readonly-note { font-family: var(--font-mono); font-size: 0.72rem; line-height: 1.5; color: var(--color-warning-300); border: 1px solid color-mix(in srgb, var(--color-warning-400) 30%, transparent); background: color-mix(in srgb, var(--color-warning-900) 25%, transparent); padding: 0.6rem 0.8rem; margin-top: 0.85rem; }
	.mail-pager { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 0.75rem; border-top: 1px solid var(--border-dim); padding-top: 1rem; margin-top: 0.5rem; }
	.mail-form { display: grid; gap: 1.1rem; border: 1px solid var(--border); background: rgba(255,255,255,0.02); padding: 1.25rem; }
	.mail-body { min-height: 10rem; line-height: 1.6; resize: vertical; }
	.mail-form-grid { display: grid; gap: 1rem; }
	@media (min-width: 48rem) { .mail-form-grid { grid-template-columns: 1fr 1fr; } }
	.mail-hint { font-family: var(--font-mono); font-size: 0.62rem; color: var(--color-surface-500); margin-top: 0.35rem; }
	.mail-preview-form { display: flex; flex-wrap: wrap; align-items: flex-end; gap: 1rem; border: 1px solid var(--border); background: rgba(255,255,255,0.02); padding: 1rem 1.25rem; margin-bottom: 1.25rem; }
	.mail-preview-btn { min-height: 2.5rem; }
	.mail-preview-card { border: 1px solid color-mix(in srgb, var(--color-primary-400) 40%, transparent); background: rgba(255,255,255,0.02); padding: 1.25rem; display: grid; gap: 0.5rem; }
	.mail-preview-list { display: grid; gap: 0.6rem; }
	.mail-preview-list dt { font-family: var(--font-mono); font-size: 0.62rem; font-weight: 700; letter-spacing: 0.16em; text-transform: uppercase; color: var(--color-surface-400); }
	.mail-preview-list dd { font-size: 0.9rem; color: var(--color-surface-100); overflow-wrap: anywhere; }
	.mail-preview-body-label { font-family: var(--font-mono); font-size: 0.62rem; font-weight: 700; letter-spacing: 0.16em; text-transform: uppercase; color: var(--color-surface-400); margin-top: 0.75rem; }
	.mail-preview-body { white-space: pre-wrap; overflow-wrap: anywhere; font-family: var(--font-mono); font-size: 0.85rem; line-height: 1.65; border: 1px solid var(--border-dim); background: rgba(0,0,0,0.25); padding: 1rem; max-height: 22rem; overflow-y: auto; }
	.mail-preview-body:focus-visible { outline: 2px solid var(--color-primary-300); outline-offset: 2px; }
	.mail-send-form { display: flex; flex-direction: column; gap: 1rem; border-top: 1px solid var(--border-dim); padding-top: 1.25rem; margin-top: 0.75rem; }
	.mail-confirm { display: flex; align-items: flex-start; gap: 0.6rem; font-size: 0.9rem; line-height: 1.5; color: var(--color-surface-100); cursor: pointer; }
	.mail-confirm input { width: 1.1rem; height: 1.1rem; margin-top: 0.15rem; accent-color: var(--color-primary-500); flex-shrink: 0; }
	.mail-confirm input:focus-visible { outline: 2px solid var(--color-primary-300); outline-offset: 2px; }
	.mail-send-btn { align-self: flex-start; }
	.mail-history { list-style: none; margin: 0; padding: 0; }
	.mail-history-row { display: flex; align-items: flex-start; justify-content: space-between; gap: 1rem; border-top: 1px solid var(--border-dim); padding: 1rem 0; }
	.mail-history-row:first-child { border-top: 0; padding-top: 0.25rem; }
</style>
