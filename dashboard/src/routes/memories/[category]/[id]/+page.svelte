<script lang="ts">
	import { enhance } from '$app/forms';
	import Markdown from '$lib/Markdown.svelte';
	import { parseMarkdown } from '$lib/markdown';
	import { formatProvenance } from '$lib/provenance';
	import { prefersReducedMotion } from 'svelte/motion';
	import { fade, fly } from 'svelte/transition';

	let { data, form } = $props();

	const blocks = $derived(parseMarkdown(data.memory.document));
	const provenance = $derived(formatProvenance(data.memory));
	const lifecycle = $derived(String(data.memory.metadata.lifecycle_status ?? 'active'));
	const badgeClass = $derived(
		lifecycle === 'active'
			? 'badge preset-tonal-success'
			: lifecycle === 'forgotten'
				? 'badge preset-tonal-error'
				: 'badge preset-tonal-warning'
	);
	const backHref = $derived(`/?category=${encodeURIComponent(data.memory.category)}#records`);
	const threadOffsetParam = (offset: number) => `?thread_offset=${offset}`;

	const reduceMotion = prefersReducedMotion.current;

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
				if (result.type === 'success') reasonInput = '';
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
				field.className = 'fixed left-0 top-0 pointer-events-none opacity-0';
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

<main id="main-content" tabindex="-1" class="mx-auto w-full max-w-5xl min-w-0">
	<div class="py-8 md:py-12">
		<nav aria-label="Breadcrumb" class="mb-8 flex flex-wrap items-center gap-2 text-sm">
			<a class="text-surface-400 transition-colors hover:text-surface-100 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400" href={backHref}><span aria-hidden="true">←</span> Back to {data.memory.category} records</a>
			<span aria-hidden="true" class="text-surface-600">/</span>
			<span aria-current="page" class="font-mono text-surface-300 wrap-anywhere">{data.memory.id}</span>
		</nav>

		<header class="flex flex-col gap-6 border-b border-surface-800 pb-8 lg:flex-row lg:items-start lg:justify-between" transition:fade={{ duration: reduceMotion ? 0 : 220 }}>
			<div class="min-w-0 flex-1">
				<p class="mb-4 flex flex-wrap items-center gap-2">
					<span class={badgeClass}>{lifecycle}</span>
					<span class="badge preset-tonal-surface">{data.memory.category}</span>
					{#if data.dateLabel}
						<time class="text-sm text-surface-400" datetime={data.dateTime ?? undefined}>{data.dateLabel}</time>
					{/if}
				</p>
				<h1 class="text-3xl font-semibold leading-tight tracking-tight text-surface-100 wrap-anywhere">{data.title}</h1>
				{#if provenance}
					<p class="mt-3 text-sm leading-relaxed text-surface-400 wrap-anywhere">{provenance}</p>
				{/if}
				<p class="mt-2 font-mono text-sm text-surface-500 wrap-anywhere">#{data.memory.id}</p>
			</div>

			<div class="flex flex-wrap items-center gap-2 lg:shrink-0 lg:justify-end">
				<button type="button" class="btn preset-filled-primary-500 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400" onclick={copyLink} disabled={copying} aria-describedby="copy-status">
					{copying ? 'copying…' : 'copy link'}
				</button>
				{#if data.originals && lifecycle === 'active'}
					<a class="btn preset-tonal-surface focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400" href={data.originalPath} download>Download original ↓</a>
					{#if data.memory.category === 'documents' && /[.]pdf$/i.test(String(data.memory.metadata.file_path))}
						<a class="btn preset-tonal-surface focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400" href={data.originalPath + '?preview=pdf'} target="_blank" rel="noopener noreferrer">View PDF</a>
					{/if}
				{/if}
				<form method="POST" class="flex flex-wrap items-center gap-2" use:enhance={enhanceLifecycle} aria-busy={pendingLifecycle !== null}>
					<label class="sr-only" for="reader-lifecycle-reason">Lifecycle reason</label>
					<input id="reader-lifecycle-reason" class="input min-h-11 w-44" type="text" name="reason" bind:value={reasonInput} maxlength="500" placeholder="Reason (optional)" disabled={pendingLifecycle !== null}/>
					{#if lifecycle === 'active'}
						<button type="submit" formaction="?/archive" class="btn preset-tonal-warning min-h-11" disabled={pendingLifecycle !== null}>{pendingLifecycle === 'archive' ? 'archiving…' : 'archive'}</button>
						<button type="submit" formaction="?/forget" class="btn preset-tonal-error min-h-11" disabled={pendingLifecycle !== null}>{pendingLifecycle === 'forget' ? 'forgetting…' : 'forget'}</button>
					{:else}
						<button type="submit" formaction="?/restore" class="btn preset-tonal-success min-h-11" disabled={pendingLifecycle !== null}>{pendingLifecycle === 'restore' ? 'restoring…' : 'restore'}</button>
					{/if}
				</form>
				<span id="copy-status" role="status" aria-live="polite" class="min-h-5 w-full text-sm text-primary-300 lg:text-right">
					{#if copyStatus}{copyStatus}{/if}
				</span>
			</div>
		</header>

		{#if form?.message}
			<p role="status" class="card mt-6 p-4 text-sm {form.error ? 'preset-tonal-error' : 'preset-tonal-primary'}" transition:fade={{ duration: reduceMotion ? 0 : 180 }}>{form.message}</p>
		{/if}

		<div class="grid gap-12 pt-10 lg:grid-cols-3">
			<div class="min-w-0 lg:col-span-2">
				<article aria-label={`Source document: ${data.title}`} transition:fade={{ duration: reduceMotion ? 0 : 260, delay: reduceMotion ? 0 : 60 }}>
					{#if data.isEmail || data.memory.category === 'documents'}
						<div class="whitespace-pre-wrap text-base leading-7 text-surface-100 wrap-anywhere">{data.memory.document}</div>
					{:else if blocks.length}
						<Markdown {blocks} />
					{:else}
						<p class="text-sm text-surface-400">This memory has no readable content.</p>
					{/if}
				</article>

				{#if data.isEmail}
					<section class="mt-12 border-t border-surface-800 pt-8" aria-labelledby="thread-heading">
						<div class="mb-5 flex flex-wrap items-baseline justify-between gap-2">
							<h2 id="thread-heading" class="text-base font-semibold text-surface-100">Email thread</h2>
							{#if data.thread}
								<p class="text-sm text-surface-400" aria-live="polite">
									{#if data.thread.messages.length}
										Showing {data.thread.rangeStart}–{data.thread.rangeEnd} of {data.thread.total}
									{:else}
										No thread messages
									{/if}
								</p>
							{/if}
						</div>

						{#if data.threadUnavailable}
							<p class="mb-4 border-l-2 border-warning-500 pl-4 text-sm leading-relaxed text-warning-300" role="note">Thread preview is unavailable right now. The email above is unaffected.</p>
						{:else if data.thread}
							{#if data.thread.partial}
								<p class="mb-4 border-l-2 border-warning-500 pl-4 text-sm leading-relaxed text-warning-300" role="note">This thread preview is partial — some messages may be missing.</p>
							{/if}
							{#if data.thread.messages.length === 0}
								<p class="py-2 text-sm text-surface-400">No other messages were returned for this thread.</p>
							{:else}
								<ol class="divide-y divide-surface-800">
									{#each data.thread.messages as message, i (message.id || message.snippet)}
										<li class="py-5 first:pt-0 last:pb-0" transition:fly={{ y: reduceMotion ? 0 : 8, duration: reduceMotion ? 0 : 200, delay: reduceMotion ? 0 : Math.min(i * 40, 160) }}>
											<div class="mb-1 flex flex-wrap items-baseline gap-x-3 gap-y-1">
												{#if message.href && !message.isCurrent}
													<a class="text-base font-semibold text-surface-100 wrap-anywhere transition-colors hover:text-primary-300 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400" href={message.href}>{message.subject ?? 'Message'}</a>
												{:else}
													<span class="text-base font-semibold text-surface-100 wrap-anywhere">{message.subject ?? 'Message'}{#if message.isCurrent}<span class="sr-only">(current message)</span>{/if}</span>
												{/if}
												{#if message.isCurrent}<span class="badge preset-tonal-primary">this email</span>{/if}
												{#if message.dateLabel}<span class="text-sm text-surface-400">{message.dateLabel}</span>{/if}
											</div>
											{#if message.sender}<p class="mb-1 text-sm text-surface-400 wrap-anywhere">from: {message.sender}</p>{/if}
											<p class="line-clamp-4 text-sm leading-relaxed text-surface-300">{message.snippet || 'No preview text.'}</p>
											{#if message.href && !message.isCurrent}
												<a class="mt-3 inline-flex items-center gap-1 text-sm font-medium text-primary-400 transition-colors hover:text-primary-300 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400" href={message.href}>read message <span aria-hidden="true">→</span></a>
											{/if}
										</li>
									{/each}
								</ol>
							{/if}

							{#if data.thread.hasPrev || data.thread.hasNext}
								<nav class="mt-6 flex flex-wrap items-center justify-between gap-3 border-t border-surface-800 pt-5" aria-label="Thread pages">
									{#if data.thread.hasPrev}
										<a class="btn preset-tonal-surface focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400" href={threadOffsetParam(data.thread.prevOffset)} rel="prev">← newer messages</a>
									{:else}
										<button type="button" class="btn preset-tonal-surface opacity-50" disabled>← newer messages</button>
									{/if}
									<span class="text-sm text-surface-400">
										{data.thread.messages.length ? `Showing ${data.thread.rangeStart}–${data.thread.rangeEnd} of ${data.thread.total}` : 'No messages'}
									</span>
									{#if data.thread.hasNext}
										<a class="btn preset-tonal-surface focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400" href={threadOffsetParam(data.thread.nextOffset)} rel="next">older messages →</a>
									{:else}
										<button type="button" class="btn preset-tonal-surface opacity-50" disabled>older messages →</button>
									{/if}
								</nav>
							{/if}
						{/if}
					</section>
				{/if}
			</div>

			<aside class="min-w-0" aria-labelledby="provenance-heading">
				<section>
					<h2 id="provenance-heading" class="mb-4 text-base font-semibold text-surface-100">Source provenance</h2>
					<dl class="divide-y divide-surface-800 border-t border-surface-800">
						{#each data.provenanceDetails as detail (detail.label)}
							<div class="py-3">
								<dt class="text-sm text-surface-500">{detail.label}</dt>
								<dd class="mt-1 text-sm leading-relaxed text-surface-100 wrap-anywhere">{#if detail.href}<a class="text-primary-300 underline underline-offset-2 transition-colors hover:text-primary-200 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400" href={detail.href}>{detail.value} <span aria-hidden="true">→</span></a>{:else}{detail.value}{/if}</dd>
							</div>
						{/each}
					</dl>
				</section>

				{#if data.isEmail && data.originals && lifecycle === 'active'}
					<section class="mt-10 border-t border-surface-800 pt-8" aria-labelledby="attachments-heading">
						<h2 id="attachments-heading" class="mb-4 text-base font-semibold text-surface-100">Attachments</h2>
						{#if data.attachmentsUnavailable}
							<p class="border-l-2 border-warning-500 pl-4 text-sm leading-relaxed text-warning-300" role="note">Attachments are unavailable right now.</p>
						{:else if data.attachments.length === 0}
							<p class="text-sm text-surface-400">No attachments.</p>
						{:else}
							<ul class="divide-y divide-surface-800 border-t border-surface-800">
								{#each data.attachments as attachment (attachment.index)}
									<li>
										<a class="flex items-baseline gap-3 py-3 text-sm text-surface-100 transition-colors hover:text-primary-300 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400" href={attachment.href} download>
											<span class="min-w-0 flex-1 wrap-anywhere">{attachment.name}</span>
											{#if attachment.sizeLabel}<span class="whitespace-nowrap text-surface-400">{attachment.sizeLabel}</span>{/if}
											<span aria-hidden="true" class="text-surface-400">↓</span>
										</a>
									</li>
								{/each}
							</ul>
						{/if}
					</section>
				{/if}
			</aside>
		</div>
	</div>
</main>
