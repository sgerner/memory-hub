<script lang="ts">
	import { enhance } from '$app/forms';
	import Markdown from '$lib/Markdown.svelte';
	import { parseMarkdown } from '$lib/markdown';
	import {
		MEMORY_KINDS,
		RETENTION_TIERS,
		formatHistoryAuditLine,
		isValidMemoryKind,
		isValidRetentionTier,
		memoryHref,
		memoryLifecycleStatus,
		supersessionTarget,
		type MemoryKind,
		type RetentionTier,
		type RevisionHistory
	} from '$lib/memory-reader';
	import { formatProvenance } from '$lib/provenance';
	import { tick } from 'svelte';
	import { prefersReducedMotion } from 'svelte/motion';
	import { fade, fly } from 'svelte/transition';

	let { data, form } = $props();

	const isPlainText = $derived(data.isEmail || data.memory.category === 'documents');
	const blocks = $derived(isPlainText ? [] : parseMarkdown(data.memory.document));
	const provenance = $derived(formatProvenance(data.memory));
	const relatedLinks = $derived(data.relatedLinks ?? []);
	const linkedRelatedCount = $derived(relatedLinks.filter((link) => link.href !== null).length);
	const nonNavigableRelatedLinks = $derived(relatedLinks.filter((link) => link.href === null));
	const lifecycle = $derived(memoryLifecycleStatus(data.memory));
	const isSuperseded = $derived(
		Boolean(String(data.memory.metadata.superseded_by_id ?? '').trim())
	);
	const replacementTarget = $derived(supersessionTarget(data.memory, 'superseded_by'));
	const predecessorTarget = $derived(supersessionTarget(data.memory, 'supersedes'));
	const baseMemoryHref = $derived(memoryHref(data.memory.category, data.memory.id));
	const compareToggleHref = $derived(
		data.comparePrevious ? baseMemoryHref : `${baseMemoryHref}?compare=previous`
	);
	const badgeClassForStatus = (status: string) =>
		status === 'active'
			? 'badge preset-tonal-success'
			: status === 'forgotten'
				? 'badge preset-tonal-error'
				: 'badge preset-tonal-warning';
	const badgeClass = $derived(badgeClassForStatus(lifecycle));
	function activeHeadNoticeFor(history: RevisionHistory | null) {
		return history?.head && !history.head.isCurrent && history.head.href
			? {
					head: history.head,
					count: history.count
				}
			: null;
	}
	function historyDiagnosticNoticeFor(history: RevisionHistory | null): string | null {
		if (!history) return null;
		if (history.truncated && history.brokenLink) {
			return 'Chain is incomplete: history reached the hop limit and encountered a missing linked revision.';
		}
		if (history.truncated) {
			return 'Chain is incomplete: history reached the maximum hop limit and some revisions are not shown.';
		}
		if (history.brokenLink) {
			return 'Chain is incomplete: a linked revision could not be loaded (missing or inaccessible).';
		}
		return null;
	}
	const backHref = $derived(`/?category=${encodeURIComponent(data.memory.category)}#records`);
	const threadOffsetParam = (offset: number) => `?thread_offset=${offset}`;
	const memoryKey = $derived(`${data.memory.category}:${data.memory.id}`);

	const defaultKind = $derived<MemoryKind>(
		isValidMemoryKind(String(data.memory.metadata.memory_kind ?? ''))
			? (String(data.memory.metadata.memory_kind) as MemoryKind)
			: 'fact'
	);
	const canSupersede = $derived(
		(lifecycle === 'active' || lifecycle === 'expired') && !isSuperseded
	);
	const defaultRetention = $derived.by<RetentionTier>(() => {
		const raw = String(data.memory.metadata.retention ?? '');
		if (isValidRetentionTier(raw)) {
			if (lifecycle === 'expired' && raw === 'ephemeral') return 'normal';
			return raw;
		}
		return 'normal';
	});

	const supersedeError = $derived(
		form?.operation === 'supersede' && Boolean(form.error) ? form : null
	);

	const initialContent = $derived(
		supersedeError && typeof supersedeError.content === 'string'
			? supersedeError.content
			: data.memory.document
	);
	const initialKind = $derived<MemoryKind>(
		supersedeError && typeof supersedeError.kind === 'string' && isValidMemoryKind(supersedeError.kind)
			? supersedeError.kind
			: defaultKind
	);
	const initialRetention = $derived<RetentionTier>(
		supersedeError &&
			typeof supersedeError.retention === 'string' &&
			isValidRetentionTier(supersedeError.retention)
			? supersedeError.retention
			: defaultRetention
	);
	const initialReason = $derived(
		supersedeError && typeof supersedeError.reason === 'string' ? supersedeError.reason : ''
	);

	const reduceMotion = prefersReducedMotion.current;

	let copyStatus = $state('');
	let copying = $state(false);
	let copyButtonEl = $state<HTMLButtonElement | undefined>();
	let copyTimer: ReturnType<typeof setTimeout> | undefined;
	let pendingLifecycle = $state<string | null>(null);
	let reasonInput = $state('');
	let archiveButtonEl = $state<HTMLButtonElement | undefined>();
	let restoreButtonEl = $state<HTMLButtonElement | undefined>();

	let supersedeOpenOverride = $state<boolean | null>(null);
	let supersedeTriggerEl = $state<HTMLButtonElement | undefined>();
	let supersedeContentEl = $state<HTMLTextAreaElement | undefined>();
	let pendingSupersede = $state(false);
	let draftContent = $state<string | null>(null);
	let draftKind = $state<MemoryKind | null>(null);
	let draftRetention = $state<RetentionTier | null>(null);
	let draftReason = $state<string | null>(null);
	let trackedMemoryKey = '';

	const supersedeOpen = $derived(
		canSupersede && (supersedeOpenOverride ?? Boolean(supersedeError))
	);

	$effect(() => {
		const currentKey = memoryKey;
		if (trackedMemoryKey && trackedMemoryKey !== currentKey) {
			supersedeOpenOverride = null;
			draftContent = null;
			draftKind = null;
			draftRetention = null;
			draftReason = null;
		}
		trackedMemoryKey = currentKey;
	});

	function toggleSupersede() {
		if (supersedeOpen) {
			void closeSupersede();
		} else {
			supersedeOpenOverride = true;
		}
	}

	async function closeSupersede() {
		supersedeOpenOverride = false;
		draftContent = null;
		draftKind = null;
		draftRetention = null;
		draftReason = null;
		await tick();
		supersedeTriggerEl?.focus();
	}

	const enhanceSupersede = ({ submitter }: { submitter: HTMLElement | null }) => {
		pendingSupersede = true;
		return async ({
			update,
			result
		}: {
			update: (options?: { reset?: boolean }) => Promise<void>;
			result: { type: string };
		}) => {
			try {
				await update({ reset: false });
				if (result.type === 'failure') {
					supersedeOpenOverride = true;
				}
			} finally {
				pendingSupersede = false;
			}
			await tick();
			if (document.activeElement !== document.body) return;
			if (result.type === 'failure' && supersedeContentEl?.isConnected) {
				supersedeContentEl.focus();
			} else if (submitter instanceof HTMLElement && submitter.isConnected) {
				submitter.focus();
			}
		};
	};

	const enhanceLifecycle = ({ action, submitter }: { action: URL; submitter: HTMLElement | null }) => {
		pendingLifecycle = action.search.replace(/^\?\//, '') || 'lifecycle';
		return async ({ update, result }: { update: () => Promise<void>; result: { type: string } }) => {
			try {
				await update();
				if (result.type === 'success') reasonInput = '';
			} finally {
				pendingLifecycle = null;
			}
			await tick();
			if (result.type === 'success') {
				const nextButton = lifecycle === 'active' ? archiveButtonEl : restoreButtonEl;
				if (nextButton?.isConnected) {
					nextButton.focus();
				} else if (submitter instanceof HTMLElement && submitter.isConnected) {
					submitter.focus();
				}
			} else if (submitter instanceof HTMLElement && submitter.isConnected) {
				submitter.focus();
			}
		};
	};

	async function copyLink() {
		if (copying) return;
		const shouldRestoreFocus = Boolean(copyButtonEl && document.activeElement === copyButtonEl);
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
		if (shouldRestoreFocus) {
			await tick();
			if (document.activeElement === document.body && copyButtonEl?.isConnected) {
				copyButtonEl.focus();
			}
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

		<header class="flex flex-col gap-6 border-b border-surface-800 pb-8 lg:flex-row lg:items-start lg:justify-between">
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
				<button
					bind:this={copyButtonEl}
					type="button"
					class="btn min-h-11 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400 {isSuperseded ? 'preset-tonal-surface border border-surface-700 hover:border-surface-500' : 'preset-filled-primary-500'}"
					onclick={copyLink}
					disabled={copying}
					aria-describedby="copy-status"
				>
					{copying ? 'copying…' : 'copy link'}
				</button>
				{#if isSuperseded && replacementTarget}
					<a
						class="btn preset-filled-primary-500 min-h-11 font-medium focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400"
						href={replacementTarget.href}
					>
						Open replacement <span aria-hidden="true">→</span>
					</a>
				{/if}
				{#if canSupersede}
					<button
						bind:this={supersedeTriggerEl}
						type="button"
						class="btn min-h-11 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400 {supersedeOpen ? 'preset-tonal-primary ring-1 ring-primary-400/60' : 'preset-tonal-surface border border-surface-700 hover:border-surface-500'}"
						aria-expanded={supersedeOpen}
						aria-controls="supersede-composer"
						onclick={toggleSupersede}
						disabled={pendingLifecycle !== null || pendingSupersede}
					>
						Supersede
					</button>
				{/if}
				{#if data.originals && lifecycle === 'active'}
					<a class="btn preset-tonal-surface min-h-11 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400" href={data.originalPath} download>Download original ↓</a>
					{#if data.memory.category === 'documents' && /[.]pdf$/i.test(String(data.memory.metadata.file_path))}
						<a class="btn preset-tonal-surface min-h-11 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400" href={data.originalPath + '?preview=pdf'} target="_blank" rel="noopener noreferrer">View PDF</a>
					{/if}
				{/if}
				{#if lifecycle !== 'expired' && (lifecycle === 'active' || !isSuperseded)}
					<form method="POST" class="flex flex-wrap items-center gap-2" use:enhance={enhanceLifecycle} aria-busy={pendingLifecycle !== null}>
						<label class="sr-only" for="reader-lifecycle-reason">Lifecycle reason</label>
						<input id="reader-lifecycle-reason" class="input min-h-11 w-44" type="text" name="reason" bind:value={reasonInput} maxlength="500" placeholder="Reason (optional)" disabled={pendingLifecycle !== null || pendingSupersede}/>
						{#if lifecycle === 'active'}
							<button bind:this={archiveButtonEl} type="submit" formaction="?/archive" class="btn preset-tonal-warning min-h-11" disabled={pendingLifecycle !== null || pendingSupersede}>{pendingLifecycle === 'archive' ? 'archiving…' : 'archive'}</button>
							<button type="submit" formaction="?/forget" class="btn preset-tonal-error min-h-11" disabled={pendingLifecycle !== null || pendingSupersede}>{pendingLifecycle === 'forget' ? 'forgetting…' : 'forget'}</button>
						{:else}
							<button bind:this={restoreButtonEl} type="submit" formaction="?/restore" class="btn preset-tonal-success min-h-11" disabled={pendingLifecycle !== null}>{pendingLifecycle === 'restore' ? 'restoring…' : 'restore'}</button>
						{/if}
					</form>
				{/if}
				<span id="copy-status" role="status" aria-live="polite" class="min-h-5 w-full text-sm text-primary-300 lg:text-right">
					{#if copyStatus}{copyStatus}{/if}
				</span>
			</div>
		</header>

		{#if form?.message && form.operation !== 'supersede'}
			<p role="status" class="card mt-6 p-4 text-sm {form.error ? 'preset-tonal-error' : 'preset-tonal-primary'}" transition:fade={{ duration: reduceMotion ? 0 : 180 }}>{form.message}</p>
		{/if}

		{#if lifecycle === 'expired'}
			<div
				role="status"
				class="mt-6 flex items-start gap-3 rounded-r-md border border-warning-700/40 border-l-4 border-l-warning-400 bg-warning-950/35 px-4 py-3"
			>
				<p class="text-sm text-warning-200">
					{#if isSuperseded}
						Expired ephemeral memory: this record passed its ephemeral recall window and has already been superseded. Original file downloads and in-place restore are unavailable.
					{:else}
						Expired ephemeral memory: this record passed its ephemeral recall window. Original file downloads and in-place restore are unavailable, but you can supersede it into an active memory with a longer retention tier.
					{/if}
				</p>
			</div>
		{/if}

		{#if data.historyStream}
			{#await data.historyStream then historyResult}
				{@const activeHeadNotice = activeHeadNoticeFor(historyResult.history)}
				{#if activeHeadNotice}
					<div
						role="status"
						class="mt-6 flex flex-col gap-2 rounded-r-md border border-warning-700/40 border-l-2 border-l-warning-400 bg-warning-950/35 px-4 py-2.5 sm:flex-row sm:items-center sm:justify-between"
					>
						<p class="text-sm text-warning-200">
							Superseded revision: a newer {activeHeadNotice.head.lifecycleStatus === 'active' ? 'active version' : 'revision'} exists ({activeHeadNotice.count} {activeHeadNotice.count === 1 ? 'revision' : 'revisions'} in chain). Superseded memories can't be restored.
						</p>
						<a
							class="whitespace-nowrap text-sm font-medium text-primary-400 transition-colors hover:text-primary-300 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400"
							href={activeHeadNotice.head.href}
						>
							{activeHeadNotice.head.lifecycleStatus === 'active' ? 'Open active head' : 'Open latest revision'} <span aria-hidden="true">→</span>
						</a>
					</div>
				{/if}
			{/await}
		{/if}

		<div class="grid gap-12 pt-8 lg:grid-cols-3">
			<div class="min-w-0 lg:col-span-2">
				{#if supersedeOpen}
					<section
						id="supersede-composer"
						aria-labelledby="supersede-heading"
						class="card preset-filled-surface-100-900 mb-8 border border-surface-700/80 p-6"
						transition:fly={{ y: reduceMotion ? 0 : -6, duration: reduceMotion ? 0 : 180 }}
					>
						<div class="space-y-1">
							<h2 id="supersede-heading" class="text-lg font-semibold text-surface-100">Replace with a new linked memory</h2>
							<p class="text-sm text-surface-400">Original record #{data.memory.id} stays archived for audit history and keeps its project scope.</p>
						</div>

						{#if supersedeError?.message}
							<p id="supersede-error" role="status" class="card preset-tonal-error mt-4 p-3 text-sm">{supersedeError.message}</p>
						{/if}

						<form
							method="POST"
							action="?/supersede"
							use:enhance={enhanceSupersede}
							aria-busy={pendingSupersede}
							class="mt-5 space-y-4"
						>
							<label class="label">
								<span>Replacement content</span>
								<textarea
									bind:this={supersedeContentEl}
									id="supersede-content"
									name="content"
									class="textarea min-h-32"
									rows="5"
									aria-required="true"
									aria-invalid={Boolean(supersedeError)}
									aria-describedby={supersedeError?.message ? 'supersede-error' : undefined}
									disabled={pendingSupersede}
									bind:value={() => draftContent ?? initialContent, (v) => (draftContent = v)}
								></textarea>
							</label>

							<div class="grid grid-cols-1 gap-3 sm:grid-cols-12">
								<label class="label sm:col-span-3">
									<span>Memory kind</span>
									<select
										id="supersede-kind"
										name="kind"
										class="select min-h-11"
										disabled={pendingSupersede}
										bind:value={() => draftKind ?? initialKind, (v) => (draftKind = v)}
									>
										{#each MEMORY_KINDS as option}
											<option value={option}>{option}</option>
										{/each}
									</select>
								</label>

								<label class="label sm:col-span-3">
									<span>Retention</span>
									<select
										id="supersede-retention"
										name="retention"
										class="select min-h-11"
										disabled={pendingSupersede}
										bind:value={() => draftRetention ?? initialRetention, (v) => (draftRetention = v)}
									>
										{#each RETENTION_TIERS as option}
											<option value={option} selected={option === (draftRetention ?? initialRetention)}>{option}</option>
										{/each}
									</select>
								</label>

								<label class="label sm:col-span-6">
									<span>Reason for superseding</span>
									<input
										id="supersede-reason"
										name="reason"
										type="text"
										class="input min-h-11"
										maxlength="500"
										placeholder="Optional — defaults to gateway supersede reason"
										disabled={pendingSupersede}
										bind:value={() => draftReason ?? initialReason, (v) => (draftReason = v)}
									/>
								</label>
							</div>

							<div class="flex flex-wrap items-center gap-3 pt-1">
								<button
									type="submit"
									class="btn preset-filled-primary-500 min-h-11 font-medium"
									disabled={pendingSupersede}
								>
									{pendingSupersede ? 'Saving replacement…' : 'Create replacement'}
								</button>
								<button
									type="button"
									class="btn preset-tonal-surface min-h-11"
									onclick={closeSupersede}
									disabled={pendingSupersede}
								>
									Cancel
								</button>
							</div>
						</form>
					</section>
				{/if}

				{#if predecessorTarget}
					<div class="mb-6 flex flex-wrap items-center justify-between gap-3 rounded-md border border-surface-800 bg-surface-950/40 px-4 py-3">
						<p class="text-sm text-surface-300">
							Supersedes
							<a
								class="font-mono text-primary-300 underline underline-offset-2 transition-colors hover:text-primary-200 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400"
								href={predecessorTarget.href}
							>
								{predecessorTarget.label}
							</a>
						</p>
						<a
							class="btn min-h-10 text-sm focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400 {data.comparePrevious ? 'preset-tonal-primary ring-1 ring-primary-400/60' : 'preset-tonal-surface border border-surface-700 hover:border-surface-500'}"
							href={compareToggleHref}
						>
							{data.comparePrevious ? 'Hide diff' : 'Compare with previous'}
						</a>
					</div>
				{/if}

				{#if data.comparePrevious && data.previousComparison}
					{@const comparison = data.previousComparison}
					<section
						aria-labelledby="revision-diff-heading"
						class="mb-8 rounded-md border border-surface-800 bg-surface-950/60 p-4"
					>
						<div class="mb-3 flex flex-wrap items-baseline justify-between gap-2 border-b border-surface-800 pb-3">
							<div class="flex flex-wrap items-baseline gap-2">
								<h2 id="revision-diff-heading" class="text-sm font-semibold text-surface-100">
									Changes from {comparison.target.label}
								</h2>
								{#if comparison.diff && !comparison.diff.identical}
									<span class="font-mono text-xs text-success-300">+{comparison.diff.addedCount}</span>
									<span class="font-mono text-xs text-error-300">-{comparison.diff.removedCount}</span>
								{/if}
							</div>
							<a
								class="text-xs font-medium text-primary-400 transition-colors hover:text-primary-300 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400"
								href={comparison.target.href}
							>
								Open previous revision <span aria-hidden="true">→</span>
							</a>
						</div>

						{#if comparison.unavailable}
							<p class="border-l-2 border-warning-500 pl-3 text-sm leading-relaxed text-warning-300" role="note">
								Previous revision ({comparison.target.label}) is unavailable or could not be loaded. The current document below is unaffected.
							</p>
						{:else if comparison.diff?.identical}
							<p class="text-sm text-surface-400">
								No text changes compared to {comparison.target.label}.
							</p>
						{:else if comparison.diff?.clipped && !comparison.diff.lines.length}
							<p class="text-sm text-warning-300" role="note">
								No changes in the compared portion. These documents are too long to compare in full.
							</p>
						{:else if comparison.diff}
							{#if comparison.diff.clipped}
								<p class="mb-3 border-l-2 border-warning-500 pl-3 text-xs leading-relaxed text-warning-300" role="note">
									Diff output was clipped to stay within display bounds.
								</p>
							{/if}
							<div class="overflow-x-auto rounded border border-surface-800 bg-surface-950 font-mono text-xs leading-relaxed">
								{#each comparison.diff.lines as line, index (`${index}:${line.kind}`)}
									{#if line.kind === 'hunk'}
										<div class="border-y border-surface-800/80 bg-surface-900/80 px-3 py-1 text-surface-400 first:border-t-0">
											{line.text}
										</div>
									{:else}
										<div
											class="grid grid-cols-[2.5rem_2.5rem_1.25rem_minmax(0,1fr)] gap-x-2 px-3 py-0.5 {line.kind === 'added' ? 'bg-success-950/45 text-success-200' : line.kind === 'removed' ? 'bg-error-950/45 text-error-200' : 'text-surface-300'}"
										>
											<span class="select-none text-right text-surface-500">{line.oldLineNumber ?? ''}</span>
											<span class="select-none text-right text-surface-500">{line.newLineNumber ?? ''}</span>
											<span class="select-none font-semibold" aria-hidden="true">{line.kind === 'added' ? '+' : line.kind === 'removed' ? '-' : ' '}</span>
											<span class="whitespace-pre-wrap wrap-anywhere">{#if line.kind !== 'context'}<span class="sr-only">{line.kind + ': '}</span>{/if}{line.text}</span>
										</div>
									{/if}
								{/each}
							</div>
						{/if}
					</section>
				{/if}

				<article aria-label={`Source document: ${data.title}`}>
					{#if isPlainText}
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
									{#each data.thread.messages as message (message.id || message.snippet)}
										<li class="py-5 first:pt-0 last:pb-0">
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

			<aside class="min-w-0 space-y-8" aria-label="Memory details">
				{#if data.historyStream}
					{#await data.historyStream}
						<section class="border-b border-surface-800 pb-6" aria-labelledby="revision-history-heading" aria-busy="true">
							<div class="mb-3 flex items-baseline justify-between gap-2">
								<h2 id="revision-history-heading" class="text-base font-semibold text-surface-100">Revision history</h2>
							</div>
							<p class="text-sm text-surface-400">Loading revision history…</p>
						</section>
					{:then historyResult}
						{#if historyResult.history !== null || historyResult.historyUnavailable}
							{@const history = historyResult.history}
							{@const historyDiagnosticNotice = historyDiagnosticNoticeFor(history)}
							<section class="border-b border-surface-800 pb-6" aria-labelledby="revision-history-heading">
								<div class="mb-3 flex items-baseline justify-between gap-2">
									<h2 id="revision-history-heading" class="text-base font-semibold text-surface-100">Revision history</h2>
									{#if history}
										<span class="text-xs text-surface-400">
											{history.count} {history.count === 1 ? 'revision' : 'revisions'}
										</span>
									{/if}
								</div>

								{#if historyResult.historyUnavailable}
									<p class="border-l-2 border-warning-500 pl-4 text-sm leading-relaxed text-warning-300" role="note">
										Revision history is unavailable right now. Single-hop links remain available in Source provenance below.
									</p>
								{:else if history}
									{#if historyDiagnosticNotice}
										<p class="mb-3 border-l-2 border-warning-500 pl-3 text-xs leading-relaxed text-warning-300" role="note">
											{historyDiagnosticNotice}
										</p>
									{/if}

									{#if history.items.length === 0}
										<p class="text-sm text-surface-400">No linked revisions were returned.</p>
									{:else}
										<ol class="divide-y divide-surface-800 border-t border-surface-800">
											{#each history.items as item (`${item.category}:${item.id}`)}
												{@const auditLine = formatHistoryAuditLine(item)}
												<li class="py-3 last:pb-0" aria-current={item.isCurrent ? 'page' : undefined}>
													<div class="mb-1 flex flex-wrap items-center gap-1.5">
														{#if item.dateLabel}
															<span class="text-xs font-medium text-surface-200">{item.dateLabel}</span>
														{/if}
														<span class="{badgeClassForStatus(item.lifecycleStatus)} px-1.5 py-0.5 text-[11px]">{item.lifecycleStatus}</span>
														{#if item.isCurrent}
															<span class="badge preset-tonal-primary px-1.5 py-0.5 text-[11px]">viewing</span>
														{/if}
														{#if item.isHead}
															<span class="badge preset-tonal-success px-1.5 py-0.5 text-[11px]">latest</span>
														{/if}
													</div>
													{#if item.isCurrent || !item.href}
														<div class="mb-1 font-mono text-xs text-surface-300 wrap-anywhere">
															{item.category !== data.memory.category ? `${item.category} / #${item.id}` : `#${item.id}`}
														</div>
													{:else}
														<a
															class="mb-1 inline-block font-mono text-xs text-primary-400 transition-colors hover:text-primary-300 wrap-anywhere focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400"
															href={item.href}
														>
															{item.category !== data.memory.category ? `${item.category} / #${item.id}` : `#${item.id}`}
														</a>
													{/if}
													{#if item.summary}
														<p class="truncate text-xs text-surface-400" title={item.summary}>{item.summary}</p>
													{/if}
													{#if auditLine}
														<p
															class="mt-1 line-clamp-2 font-mono text-[11px] leading-relaxed text-surface-400 wrap-anywhere"
															title={auditLine}
														>
															{auditLine}
														</p>
													{/if}
												</li>
											{/each}
										</ol>
									{/if}
								{/if}
							</section>
						{/if}
					{/await}
				{/if}

				{#if data.relatedStream}
					{#await data.relatedStream}
						{#if relatedLinks.length > 0}
							<section class="border-b border-surface-800 pb-6" aria-labelledby="related-memories-heading" aria-busy="true">
								<div class="mb-3 flex items-baseline justify-between gap-2">
									<h2 id="related-memories-heading" class="text-base font-semibold text-surface-100">Related memories</h2>
									{#if linkedRelatedCount > 0}
										<span class="text-xs text-surface-400">{linkedRelatedCount} linked</span>
									{/if}
								</div>
								<ul class="divide-y divide-surface-800 border-t border-surface-800">
									{#each relatedLinks as link (`${link.href ?? 'raw'}:${link.raw}`)}
										<li class="py-2.5 last:pb-0">
											{#if link.href}
												<a
													class="flex items-center justify-between gap-2 font-mono text-sm text-primary-300 transition-colors hover:text-primary-200 wrap-anywhere focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400"
													href={link.href}
												>
													<span>{link.label}</span>
													<span aria-hidden="true">→</span>
												</a>
											{:else}
												<span class="block font-mono text-sm text-surface-400 wrap-anywhere">{link.label}</span>
											{/if}
										</li>
									{/each}
								</ul>
							</section>
						{/if}
					{:then relatedResult}
						{@const related = relatedResult?.related ?? null}
						{@const relatedUnavailable = relatedResult?.relatedUnavailable === true}
						{#if relatedUnavailable || !related}
							{#if relatedLinks.length > 0}
								<section class="border-b border-surface-800 pb-6" aria-labelledby="related-memories-heading">
									<div class="mb-3 flex items-baseline justify-between gap-2">
										<h2 id="related-memories-heading" class="text-base font-semibold text-surface-100">Related memories</h2>
										{#if linkedRelatedCount > 0}
											<span class="text-xs text-surface-400">{linkedRelatedCount} linked</span>
										{/if}
									</div>
									<p class="mb-3 border-l-2 border-warning-500 pl-3 text-xs leading-relaxed text-warning-300" role="note">
										Related previews and backlinks are unavailable right now.
									</p>
									<ul class="divide-y divide-surface-800 border-t border-surface-800">
										{#each relatedLinks as link (`${link.href ?? 'raw'}:${link.raw}`)}
											<li class="py-2.5 last:pb-0">
												{#if link.href}
													<a
														class="flex items-center justify-between gap-2 font-mono text-sm text-primary-300 transition-colors hover:text-primary-200 wrap-anywhere focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400"
														href={link.href}
													>
														<span>{link.label}</span>
														<span aria-hidden="true">→</span>
													</a>
												{:else}
													<span class="block font-mono text-sm text-surface-400 wrap-anywhere">{link.label}</span>
												{/if}
											</li>
										{/each}
									</ul>
								</section>
							{/if}
						{:else}
							{#if related.relatedTo.length > 0 || nonNavigableRelatedLinks.length > 0}
								<section class="border-b border-surface-800 pb-6" aria-labelledby="related-memories-heading">
									<div class="mb-3 flex items-baseline justify-between gap-2">
										<h2 id="related-memories-heading" class="text-base font-semibold text-surface-100">Related memories</h2>
										{#if related.relatedTo.length > 0}
											<span class="text-xs text-surface-400">{related.relatedTo.length} linked</span>
										{/if}
									</div>
									<ul class="divide-y divide-surface-800 border-t border-surface-800">
										{#each related.relatedTo as item (`out:${item.category}:${item.id}`)}
											<li class="py-3 last:pb-0">
												<div class="mb-1 flex flex-wrap items-center gap-1.5">
													{#if item.dateLabel}
														<span class="text-xs font-medium text-surface-200">{item.dateLabel}</span>
													{/if}
													{#if item.missing}
														<span class="badge preset-tonal-warning px-1.5 py-0.5 text-[11px]">missing</span>
													{:else if item.lifecycleStatus}
														<span class="{badgeClassForStatus(item.lifecycleStatus)} px-1.5 py-0.5 text-[11px]">{item.lifecycleStatus}</span>
													{/if}
												</div>
												{#if item.href}
													<a
														class="mb-1 flex items-center justify-between gap-2 font-mono text-xs text-primary-300 transition-colors hover:text-primary-200 wrap-anywhere focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400"
														href={item.href}
													>
														<span>{item.label}</span>
														<span aria-hidden="true">→</span>
													</a>
												{:else}
													<div class="mb-1 font-mono text-xs text-surface-400 wrap-anywhere">{item.label}</div>
												{/if}
												{#if item.missing}
													<p class="text-xs text-surface-500">Referenced memory could not be found.</p>
												{:else if item.document}
													<p class="line-clamp-2 text-xs leading-relaxed text-surface-400" title={item.document}>{item.document}</p>
												{/if}
												{#if item.provenance}
													<p class="mt-1 truncate font-mono text-[11px] text-surface-500" title={item.provenance}>{item.provenance}</p>
												{/if}
											</li>
										{/each}
										{#each nonNavigableRelatedLinks as link (`raw:${link.raw}`)}
											<li class="py-2.5 last:pb-0">
												<span class="block font-mono text-sm text-surface-400 wrap-anywhere">{link.label}</span>
											</li>
										{/each}
									</ul>
								</section>
							{/if}

							{#if related.referencedBy.length > 0}
								<section class="border-b border-surface-800 pb-6" aria-labelledby="incoming-backlinks-heading">
									<div class="mb-3 flex items-baseline justify-between gap-2">
										<h2 id="incoming-backlinks-heading" class="text-base font-semibold text-surface-100">Incoming backlinks</h2>
										<span class="text-xs text-surface-400">{related.referencedBy.length}{related.truncated ? '+' : ''} citing</span>
									</div>
									{#if related.truncated}
										<p class="mb-3 border-l-2 border-warning-500 pl-3 text-xs leading-relaxed text-warning-300" role="note">
											Showing the first {related.referencedBy.length} backlinks; additional memories cite this record.
										</p>
									{/if}
									<ul class="divide-y divide-surface-800 border-t border-surface-800">
										{#each related.referencedBy as item (`in:${item.category}:${item.id}`)}
											<li class="py-3 last:pb-0">
												<div class="mb-1 flex flex-wrap items-center gap-1.5">
													{#if item.dateLabel}
														<span class="text-xs font-medium text-surface-200">{item.dateLabel}</span>
													{/if}
													{#if item.lifecycleStatus}
														<span class="{badgeClassForStatus(item.lifecycleStatus)} px-1.5 py-0.5 text-[11px]">{item.lifecycleStatus}</span>
													{/if}
												</div>
												{#if item.href}
													<a
														class="mb-1 flex items-center justify-between gap-2 font-mono text-xs text-primary-300 transition-colors hover:text-primary-200 wrap-anywhere focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400"
														href={item.href}
													>
														<span>{item.label}</span>
														<span aria-hidden="true">→</span>
													</a>
												{:else}
													<div class="mb-1 font-mono text-xs text-surface-400 wrap-anywhere">{item.label}</div>
												{/if}
												{#if item.document}
													<p class="line-clamp-2 text-xs leading-relaxed text-surface-400" title={item.document}>{item.document}</p>
												{/if}
												{#if item.provenance}
													<p class="mt-1 truncate font-mono text-[11px] text-surface-500" title={item.provenance}>{item.provenance}</p>
												{/if}
											</li>
										{/each}
									</ul>
								</section>
							{/if}
						{/if}
					{/await}
				{:else if relatedLinks.length > 0}
					<section class="border-b border-surface-800 pb-6" aria-labelledby="related-memories-heading">
						<div class="mb-3 flex items-baseline justify-between gap-2">
							<h2 id="related-memories-heading" class="text-base font-semibold text-surface-100">Related memories</h2>
							{#if linkedRelatedCount > 0}
								<span class="text-xs text-surface-400">{linkedRelatedCount} linked</span>
							{/if}
						</div>
						<ul class="divide-y divide-surface-800 border-t border-surface-800">
							{#each relatedLinks as link (`${link.href ?? 'raw'}:${link.raw}`)}
								<li class="py-2.5 last:pb-0">
									{#if link.href}
										<a
											class="flex items-center justify-between gap-2 font-mono text-sm text-primary-300 transition-colors hover:text-primary-200 wrap-anywhere focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400"
											href={link.href}
										>
											<span>{link.label}</span>
											<span aria-hidden="true">→</span>
										</a>
									{:else}
										<span class="block font-mono text-sm text-surface-400 wrap-anywhere">{link.label}</span>
									{/if}
								</li>
							{/each}
						</ul>
					</section>
				{/if}

				<section aria-labelledby="provenance-heading">
					<h2 id="provenance-heading" class="mb-4 text-base font-semibold text-surface-100">Source provenance</h2>
					<dl class="divide-y divide-surface-800 border-t border-surface-800">
						{#each data.provenanceDetails as detail (detail.label)}
							<div class="py-3">
								<dt class="text-sm text-surface-500">{detail.label}</dt>
								<dd class="mt-1 text-sm leading-relaxed text-surface-100 wrap-anywhere">{#if detail.href}<a class="text-primary-300 underline underline-offset-2 transition-colors hover:text-primary-200 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400" href={detail.href}>{detail.value} <span aria-hidden="true">→</span></a>{:else}{detail.value}{/if}</dd>
							</div>
						{/each}
						{#if data.originals && lifecycle === 'expired'}
							<div class="py-3">
								<dt class="text-sm text-surface-500">Original file</dt>
								<dd class="mt-1 text-sm leading-relaxed text-surface-300">Unavailable while expired</dd>
							</div>
						{/if}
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
