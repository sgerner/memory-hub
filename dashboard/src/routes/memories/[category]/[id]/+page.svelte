<script lang="ts">
	import { enhance } from '$app/forms';
	import Markdown from '$lib/Markdown.svelte';
	import { parseMarkdown } from '$lib/markdown';
	import { formatProvenance } from '$lib/provenance';

	let { data, form } = $props();

	const blocks = $derived(parseMarkdown(data.memory.document));
	const provenance = $derived(formatProvenance(data.memory));
	const lifecycle = $derived(String(data.memory.metadata.lifecycle_status ?? 'active'));
	const statusClass = $derived(
		lifecycle === 'active' ? 'active' : lifecycle === 'forgotten' ? 'forgotten' : 'archived'
	);
	const backHref = $derived(`/?category=${encodeURIComponent(data.memory.category)}#records`);
	const threadOffsetParam = (offset: number) => `?thread_offset=${offset}`;

	let copyStatus = $state('');
	let copying = $state(false);
	let copyTimer: ReturnType<typeof setTimeout> | undefined;
	let pendingLifecycle = $state<string | null>(null);
	let reasonInput = $state('');

	const enhanceLifecycle = ({ action }: { action: URL }) => {
		pendingLifecycle = action.search.replace(/^\?\//, '') || 'lifecycle';
		return async ({ update, result }: { update: () => Promise<void>; result: { type: string } }) => {
			try {
				await update();
				if (result.type === 'success') {
					reasonInput = '';
				}
			} finally {
				pendingLifecycle = null;
			}
		};
	};

	async function copyLink() {
		if (copying) return;
		copying = true;
		copyStatus = '';
		try {
			const url = window.location.href;
			if (navigator.clipboard?.writeText) {
				await navigator.clipboard.writeText(url);
			} else {
				const field = document.createElement('textarea');
				field.value = url;
				field.setAttribute('readonly', '');
				field.style.position = 'absolute';
				field.style.left = '-9999px';
				document.body.appendChild(field);
				field.select();
				try {
					if (!document.execCommand('copy')) throw new Error('copy failed');
				} finally {
					field.remove();
				}
			}
			copyStatus = 'Link copied to clipboard.';
		} catch {
			copyStatus = 'Copy failed — copy the address from your browser bar instead.';
		} finally {
			copying = false;
			clearTimeout(copyTimer);
			copyTimer = setTimeout(() => {
				copyStatus = '';
			}, 4000);
		}
	}
</script>

<svelte:head>
	<title>{data.title} · Memory Hub</title>
	<meta name="description" content={provenance || `Source document from ${data.memory.category}`} />
</svelte:head>

<main id="main-content" tabindex="-1" class="shell pb-24 pt-8 md:pt-12 scroll-mt-24 outline-none">
	<nav aria-label="Breadcrumb" class="reader-crumb font-mono">
		<a class="reader-back" href={backHref}><span aria-hidden="true">←</span> Back to {data.memory.category} records</a>
		<span aria-hidden="true" class="reader-crumb-sep">/</span>
		<span aria-current="page" class="text-surface-200">{data.memory.id}</span>
	</nav>

	<header class="reader-header">
		<div class="min-w-0">
			<p class="flex flex-wrap items-center gap-2 mb-3">
				<span class="status-pill {statusClass}">{lifecycle}</span>
				<span class="font-mono text-[0.65rem] text-surface-300 font-medium">{data.memory.category}</span>
				{#if data.dateLabel}
					<time class="font-mono text-[0.65rem] text-surface-400" datetime={data.dateTime ?? undefined}>{data.dateLabel}</time>
				{/if}
			</p>
			<h1 class="reader-title">{data.title}</h1>
			{#if provenance}
				<p class="memory-provenance reader-provenance">{provenance}</p>
			{/if}
			<p class="font-mono text-[0.62rem] text-surface-500 break-all">#{data.memory.id}</p>
		</div>

		<div class="reader-actions">
			<button type="button" class="ghost-btn reader-btn" onclick={copyLink} disabled={copying} aria-describedby="copy-status">
				{copying ? 'copying…' : 'copy link'}
			</button>
			{#if data.originals && lifecycle === 'active'}
				<a class="ghost-btn reader-btn" href={data.originalPath} download>Download original ↓</a>
				{#if data.memory.category === 'documents' && /[.]pdf$/i.test(String(data.memory.metadata.file_path))}
					<a class="ghost-btn reader-btn" href={data.originalPath + '?preview=pdf'} target="_blank" rel="noopener noreferrer">View PDF</a>
				{/if}
			{/if}
			<form method="POST" class="reader-lifecycle-form" use:enhance={enhanceLifecycle} aria-busy={pendingLifecycle !== null}>
				<label class="sr-only" for="reader-lifecycle-reason">Lifecycle reason</label>
				<input
					id="reader-lifecycle-reason"
					class="reader-reason-input"
					type="text"
					name="reason"
					bind:value={reasonInput}
					maxlength="500"
					placeholder="Reason (optional)"
					disabled={pendingLifecycle !== null}
				/>
				{#if lifecycle === 'active'}
					<button
						type="submit"
						formaction="?/archive"
						class="ghost-btn warn reader-btn"
						disabled={pendingLifecycle !== null}
					>
						{pendingLifecycle === 'archive' ? 'archiving…' : 'archive'}
					</button>
					<button
						type="submit"
						formaction="?/forget"
						class="ghost-btn danger reader-btn"
						disabled={pendingLifecycle !== null}
					>
						{pendingLifecycle === 'forget' ? 'forgetting…' : 'forget'}
					</button>
				{:else}
					<button
						type="submit"
						formaction="?/restore"
						class="ghost-btn restore reader-btn"
						disabled={pendingLifecycle !== null}
					>
						{pendingLifecycle === 'restore' ? 'restoring…' : 'restore'}
					</button>
				{/if}
			</form>
			<span id="copy-status" role="status" aria-live="polite" class="copy-status">
				{#if copyStatus}{copyStatus}{/if}
			</span>
		</div>
	</header>

	{#if form?.message}
		<div
			role="status"
			class="font-mono text-xs px-4 py-3 mb-6 border {form.error ? 'text-error-400 border-error-400/20 bg-error-900/20' : 'text-primary-300 border-primary-400/20 bg-primary-900/10'}"
		>
			<span class="opacity-50 mr-2">{form.error ? '!' : '→'}</span>{form.message}
		</div>
	{/if}

	<div class="reader-grid">
		<div class="min-w-0">
			<article class="reader-doc" aria-label={`Source document: ${data.title}`}>
				{#if data.isEmail || data.memory.category === 'documents'}
					<div style="white-space: pre-wrap; overflow-wrap: anywhere">{data.memory.document}</div>
				{:else if blocks.length}
					<Markdown {blocks} />
				{:else}
					<p class="font-mono text-sm text-subtle">This memory has no readable content.</p>
				{/if}
			</article>

			{#if data.isEmail}
				<section class="reader-section" aria-labelledby="thread-heading">
					<div class="flex flex-wrap items-baseline justify-between gap-2 mb-4">
						<h2 id="thread-heading" class="section-label">Email thread</h2>
						{#if data.thread}
							<p class="font-mono text-[0.62rem] text-surface-400" aria-live="polite">
								{#if data.thread.messages.length}
									Showing {data.thread.rangeStart}–{data.thread.rangeEnd} of {data.thread.total}
								{:else}
									No thread messages
								{/if}
							</p>
						{/if}
					</div>

					{#if data.threadUnavailable}
						<p class="reader-note" role="note">Thread preview is unavailable right now. The email above is unaffected.</p>
					{:else if data.thread}
						{#if data.thread.partial}
							<p class="reader-note" role="note">This thread preview is partial — some messages may be missing.</p>
						{/if}
						{#if data.thread.messages.length === 0}
							<p class="font-mono text-sm text-subtle py-4">No other messages were returned for this thread.</p>
						{:else}
							<ol class="thread-list">
								{#each data.thread.messages as message (message.id || message.snippet)}
									<li class="thread-item">
										<div class="flex flex-wrap items-baseline gap-x-3 gap-y-1 mb-1">
											{#if message.href && !message.isCurrent}
												<a class="thread-subject" href={message.href}>{message.subject ?? 'Message'}</a>
											{:else}
												<span class="thread-subject">{message.subject ?? 'Message'}{#if message.isCurrent}<span class="sr-only">(current message)</span>{/if}</span>
											{/if}
											{#if message.isCurrent}<span class="status-pill active">this email</span>{/if}
											{#if message.dateLabel}<span class="font-mono text-[0.6rem] text-surface-500">{message.dateLabel}</span>{/if}
										</div>
										{#if message.sender}<p class="font-mono text-[0.65rem] text-surface-400 mb-1">from: {message.sender}</p>{/if}
										<p class="thread-snippet">{message.snippet || 'No preview text.'}</p>
										{#if message.href && !message.isCurrent}
											<a class="thread-read" href={message.href}>read message <span aria-hidden="true">→</span></a>
										{/if}
									</li>
								{/each}
							</ol>
						{/if}

						{#if data.thread.hasPrev || data.thread.hasNext}
							<nav class="thread-nav" aria-label="Thread pages">
								{#if data.thread.hasPrev}
									<a class="ghost-btn reader-btn" href={threadOffsetParam(data.thread.prevOffset)} rel="prev">← newer messages</a>
								{:else}
									<span class="ghost-btn reader-btn is-disabled" aria-disabled="true">← newer messages</span>
								{/if}
								<span class="font-mono text-[0.62rem] text-surface-400">
									{data.thread.messages.length ? `Showing ${data.thread.rangeStart}–${data.thread.rangeEnd} of ${data.thread.total}` : 'No messages'}
								</span>
								{#if data.thread.hasNext}
									<a class="ghost-btn reader-btn" href={threadOffsetParam(data.thread.nextOffset)} rel="next">older messages →</a>
								{:else}
									<span class="ghost-btn reader-btn is-disabled" aria-disabled="true">older messages →</span>
								{/if}
							</nav>
						{/if}
					{/if}
				</section>
			{/if}
		</div>

		<aside class="reader-aside" aria-labelledby="provenance-heading">
			<section class="reader-panel">
				<h2 id="provenance-heading" class="section-label mb-4">Source provenance</h2>
				<dl class="provenance-list">
					{#each data.provenanceDetails as detail (detail.label)}
						<div class="provenance-row">
							<dt>{detail.label}</dt>
							<dd>
								{#if detail.href}
									<a class="reader-inline-link" href={detail.href}>{detail.value} <span aria-hidden="true">→</span></a>
								{:else}
									{detail.value}
								{/if}
							</dd>
						</div>
					{/each}
				</dl>

			</section>

			{#if data.isEmail && data.originals && lifecycle === 'active'}
				<section class="reader-panel" aria-labelledby="attachments-heading">
					<h2 id="attachments-heading" class="section-label mb-4">Attachments</h2>
					{#if data.attachmentsUnavailable}
						<p class="reader-note" role="note">Attachments are unavailable right now.</p>
					{:else if data.attachments.length === 0}
						<p class="font-mono text-sm text-subtle">No attachments.</p>
					{:else}
						<ul class="attachment-list">
							{#each data.attachments as attachment (attachment.index)}
								<li>
									<a class="attachment-link" href={attachment.href} download>
										<span class="attachment-name">{attachment.name}</span>
										{#if attachment.sizeLabel}<span class="attachment-size">{attachment.sizeLabel}</span>{/if}
										<span aria-hidden="true">↓</span>
									</a>
								</li>
							{/each}
						</ul>
					{/if}
				</section>
			{/if}
		</aside>
	</div>
</main>

<style>
	.reader-crumb { display: flex; flex-wrap: wrap; align-items: center; gap: 0.5rem; font-size: 0.68rem; margin-bottom: 1.5rem; overflow-wrap: anywhere; }
	.reader-back { color: var(--color-surface-400); text-decoration: none; }
	.reader-back:hover { color: var(--color-surface-100); }
	.reader-back:focus-visible, .reader-inline-link:focus-visible, .thread-subject:focus-visible, .thread-read:focus-visible, .attachment-link:focus-visible {
		outline: 2px solid var(--color-primary-300); outline-offset: 2px;
	}
	.reader-crumb-sep { color: var(--color-surface-500); }
	.reader-header { display: flex; flex-direction: column; gap: 1rem; padding-bottom: 1.5rem; border-bottom: 1px solid var(--border); margin-bottom: 1.75rem; }
	.reader-title { font-size: clamp(1.5rem, 3.5vw, 2.25rem); font-weight: 700; line-height: 1.2; overflow-wrap: anywhere; margin-bottom: 0.6rem; }
	.reader-provenance { white-space: normal; overflow: visible; text-overflow: clip; margin-bottom: 0.25rem; }
	.reader-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 0.5rem; }
	.reader-lifecycle-form { display: flex; flex-wrap: wrap; align-items: center; gap: 0.5rem; }
	.reader-reason-input {
		width: 11.5rem;
		min-height: 2rem;
		padding: 0.25rem 0.65rem;
		font-family: var(--font-mono);
		font-size: 0.72rem;
		background: rgba(255,255,255,0.03);
		border: 1px solid var(--border);
		color: var(--color-surface-100);
		border-radius: 0;
		transition: border-color 0.15s;
	}
	.reader-reason-input::placeholder { color: var(--color-surface-500); }
	.reader-reason-input:focus { border-color: color-mix(in srgb, var(--color-primary-400) 60%, transparent); outline: none; }
	.reader-reason-input:focus-visible { outline: 2px solid var(--color-primary-300); outline-offset: 2px; border-color: var(--color-primary-300); }
	.reader-btn { display: inline-flex; align-items: center; text-decoration: none; min-height: 2rem; }
	.reader-btn.is-disabled { opacity: 0.45; cursor: not-allowed; pointer-events: none; }
	.copy-status { font-family: var(--font-mono); font-size: 0.65rem; color: var(--color-primary-300); min-height: 1em; }
	.reader-grid { display: grid; gap: 2rem; align-items: start; }
	@media (min-width: 64rem) {
		.reader-header { flex-direction: row; align-items: flex-start; justify-content: space-between; }
		.reader-actions { justify-content: flex-end; flex-shrink: 0; }
		.reader-grid { grid-template-columns: minmax(0, 1fr) 19rem; }
	}
	.reader-doc { border: 1px solid var(--border); background: rgba(255,255,255,0.02); padding: clamp(1.25rem, 3vw, 2.25rem); font-size: 1rem; color: var(--color-surface-100); }
	.reader-section { margin-top: 2.5rem; border-top: 1px solid var(--border-dim); padding-top: 1.5rem; }
	.reader-note { font-family: var(--font-mono); font-size: 0.72rem; line-height: 1.5; color: var(--color-warning-300); border: 1px solid color-mix(in srgb, var(--color-warning-400) 30%, transparent); background: color-mix(in srgb, var(--color-warning-900) 25%, transparent); padding: 0.6rem 0.8rem; margin-bottom: 1rem; }
	.thread-list { list-style: none; margin: 0; padding: 0; }
	.thread-item { border-top: 1px solid var(--border-dim); padding: 1rem 0; }
	.thread-item:first-child { border-top: 0; padding-top: 0.25rem; }
	.thread-subject { font-weight: 600; color: var(--color-surface-50); text-decoration: none; overflow-wrap: anywhere; }
	.thread-subject:hover { text-decoration: underline; text-underline-offset: 3px; }
	.thread-snippet { font-family: var(--font-mono); font-size: 0.82rem; line-height: 1.65; color: var(--color-surface-200); display: -webkit-box; -webkit-line-clamp: 4; line-clamp: 4; -webkit-box-orient: vertical; overflow: hidden; }
	.thread-read { display: inline-block; margin-top: 0.4rem; font-family: var(--font-mono); font-size: 0.65rem; letter-spacing: 0.1em; text-transform: uppercase; color: var(--color-primary-300); text-decoration: none; }
	.thread-read:hover { text-decoration: underline; text-underline-offset: 3px; }
	.thread-nav { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 0.75rem; border-top: 1px solid var(--border-dim); padding-top: 1rem; margin-top: 0.5rem; }
	.reader-aside { display: grid; gap: 1rem; min-width: 0; }
	.reader-panel { border: 1px solid var(--border); background: rgba(255,255,255,0.02); padding: 1.25rem; }
	.provenance-list { margin: 0; display: grid; gap: 0.85rem; }
	.provenance-row dt { font-family: var(--font-mono); font-size: 0.6rem; font-weight: 700; letter-spacing: 0.16em; text-transform: uppercase; color: var(--color-surface-400); margin-bottom: 0.15rem; }
	.provenance-row dd { margin: 0; font-size: 0.85rem; line-height: 1.5; color: var(--color-surface-100); overflow-wrap: anywhere; }
	.reader-panel-note { font-size: 0.8rem; line-height: 1.6; color: var(--color-surface-400); margin-top: 1rem; }
	.reader-inline-link { color: var(--color-primary-300); text-decoration: underline; text-underline-offset: 3px; }
	.attachment-list { list-style: none; margin: 0; padding: 0; display: grid; gap: 0.5rem; }
	.attachment-link { display: flex; align-items: baseline; gap: 0.6rem; font-family: var(--font-mono); font-size: 0.72rem; color: var(--color-surface-100); text-decoration: none; border: 1px solid var(--border); padding: 0.65rem 0.8rem; }
	.attachment-link:hover { border-color: rgba(255,255,255,0.2); background: rgba(255,255,255,0.04); }
	.attachment-name { flex: 1; min-width: 0; overflow-wrap: anywhere; }
	.attachment-size { color: var(--color-surface-400); white-space: nowrap; }
</style>
