<script lang="ts">
	import Outcomes from './Outcomes.svelte';
	import WorkEditor from './WorkEditor.svelte';
	import { findingUrl } from './outcomes';
	import { enhance } from '$app/forms';
	import { goto } from '$app/navigation';
	import { tick } from 'svelte';
	import { fade, fly } from 'svelte/transition';
	import { prefersReducedMotion } from 'svelte/motion';
	import { toDomIdSlug } from '$lib/dom-id';
	import { createPersonalEnhancer, restoreSubmitterFocus } from '$lib/personal-enhance';
	import {
		buildTimelineHref,
		formatChronicleEmptyMessage,
		formatChronicleSubtitle,
		normalizeChronicleItems
	} from '$lib/chronicle-lineage';
	import {
		formatFocusDiagnostics,
		formatRecallDiagnostics,
		formatScoreBreakdown,
		resolveRowScore
	} from '$lib/recall-explain';
	import { contextualActionLabel } from '$lib/a11y-links';
	import { isWorkEditable, draftTrackedWork, dueDateLabel, followUpMessage } from '$lib/radar-work';

	let {data, form} = $props();
	const reducedMotion = $derived(prefersReducedMotion.current);
	const overflowViews = $derived(data.views.slice(3));
	const activeOverflowView = $derived(overflowViews.includes(data.view) ? data.view : null);
	let moreOpen = $state(false);
	let detailsEl = $state<HTMLDetailsElement | null>(null);
	let summaryEl = $state<HTMLElement | null>(null);
	let dismissedInspectedForm = $state.raw<unknown>(null);
	let pageHeadingEl = $state<HTMLHeadingElement | undefined>();
	let trackedWorkSummaryEl = $state<HTMLElement | undefined>();
	let finishButtonEls = $state<Record<string, HTMLButtonElement | undefined>>({});
	let inspectButtonEls = $state<Record<string, HTMLButtonElement | undefined>>({});
	let triageActionButtonEls = $state<Record<string, HTMLButtonElement | undefined>>({});
	const pendingRemovedIndex = new Map<string, number>();

	type AskAnswer = NonNullable<NonNullable<typeof form>['answer']>;
	let preservedAsk = $state<{ answer: AskAnswer; query: string; explain: boolean } | null>(null);

	const enhancePersonalForm = createPersonalEnhancer();
	const enhanceAskOrWatch = createPersonalEnhancer({
		onSubmit: ({ intent }) => {
			if (intent === 'ask') preservedAsk = null;
		}
	});
	const enhanceTodayWorkForm = createPersonalEnhancer({
		onSubmit: ({ intent, formData }) => {
			if (intent !== 'finish') return;
			const id = String(formData.get('id') ?? '').trim();
			if (!id) return;
			const index = (data.result.items ?? []).findIndex((item) => item.id === id);
			pendingRemovedIndex.set(`today:${id}`, index);
		},
		onAfterUpdate: ({ intent, formData, result, submitter }) => {
			const id = String(formData.get('id') ?? '').trim();
			const key = `today:${id}`;
			const removedIndex = pendingRemovedIndex.get(key) ?? -1;
			pendingRemovedIndex.delete(key);

			if (intent !== 'finish' || result.type !== 'success') {
				restoreSubmitterFocus(submitter);
				return;
			}

			const remaining = data.result.items ?? [];
			if (remaining.some((item) => item.id === id)) {
				restoreSubmitterFocus(submitter);
				return;
			}

			const targetIndex =
				removedIndex >= 0 ? Math.min(removedIndex, remaining.length - 1) : 0;
			const nextItem = remaining[targetIndex];
			const nextControl = nextItem
				? (finishButtonEls[nextItem.id] ?? inspectButtonEls[nextItem.id])
				: undefined;
			if (nextControl?.isConnected) {
				nextControl.focus();
			} else if (trackedWorkSummaryEl?.isConnected) {
				trackedWorkSummaryEl.focus();
			} else if (pageHeadingEl?.isConnected) {
				pageHeadingEl.focus();
			}
		}
	});
	const enhanceTriageForm = createPersonalEnhancer({
		onSubmit: ({ formData }) => {
			const id = String(formData.get('id') ?? '').trim();
			if (!id) return;
			const index = (data.result.items ?? []).findIndex((item) => item.id === id);
			pendingRemovedIndex.set(`triage:${id}`, index);
		},
		onAfterUpdate: ({ formData, result, submitter }) => {
			const id = String(formData.get('id') ?? '').trim();
			const key = `triage:${id}`;
			const removedIndex = pendingRemovedIndex.get(key) ?? -1;
			pendingRemovedIndex.delete(key);

			if (result.type !== 'success') {
				restoreSubmitterFocus(submitter);
				return;
			}

			const remaining = data.result.items ?? [];
			if (remaining.some((item) => item.id === id)) {
				restoreSubmitterFocus(submitter);
				return;
			}

			const targetIndex =
				removedIndex >= 0 ? Math.min(removedIndex, remaining.length - 1) : 0;
			const nextItem = remaining[targetIndex];
			const nextControl = nextItem ? triageActionButtonEls[nextItem.id] : undefined;
			if (nextControl?.isConnected) {
				nextControl.focus();
			} else if (pageHeadingEl?.isConnected) {
				pageHeadingEl.focus();
			}
		}
	});

	$effect(() => {
		if (data.view !== 'Ask') {
			preservedAsk = null;
		} else if (form?.answer) {
			preservedAsk = {
				answer: form.answer,
				query: form.query ?? '',
				explain: Boolean(form.explain)
			};
		}
	});

	const activeAnswer = $derived(
		data.view === 'Ask' ? (form?.answer ?? preservedAsk?.answer ?? null) : null
	);
	const askQuery = $derived(
		data.view === 'Ask' ? (form?.query ?? preservedAsk?.query ?? '') : (form?.query || '')
	);
	const askExplain = $derived(
		data.view === 'Ask' ? Boolean(form?.explain ?? preservedAsk?.explain) : Boolean(form?.explain)
	);

	const inspectedWork = $derived(
		data.view === 'Today' && form?.inspectedWork && dismissedInspectedForm !== form
			? form.inspectedWork
			: null
	);

	const askExplanation = $derived(data.view === 'Ask' ? activeAnswer?.explanation : null);
	const recallDiagnostics = $derived(formatRecallDiagnostics(askExplanation));
	const focusDiagnostics = $derived(formatFocusDiagnostics(askExplanation?.focus));
	const diagnosticsSummaryText = $derived(
		[recallDiagnostics?.summary, recallDiagnostics?.scope, focusDiagnostics?.summary]
			.filter(Boolean)
			.join(' · ')
	);
	const hasDiagnostics = $derived(
		Boolean(
			diagnosticsSummaryText ||
				(recallDiagnostics?.warnings.length ?? 0) > 0 ||
				(recallDiagnostics?.drops?.length ?? 0) > 0 ||
				(focusDiagnostics?.drops?.length ?? 0) > 0
		)
	);
	const activeDropLabels = $derived([
		...(recallDiagnostics?.drops ?? []).map((drop) => drop.label),
		...(focusDiagnostics?.drops ?? []).map((drop) => drop.label)
	]);
	const chronicleItems = $derived(
		data.view === 'Timeline' ? normalizeChronicleItems(data.chronicle?.items) : []
	);
	const chronicleSubtitle = $derived(
		data.view === 'Timeline'
			? formatChronicleSubtitle(
					chronicleItems.length,
					data.timelineFilters ?? {},
					data.chronicle?.asOf,
					data.chronicle?.knownAt
				)
			: ''
	);
	const radarTarget = $derived(data.radarId
		? data.result.items?.find(item => item.id === data.radarId || item.duplicate_ids?.includes(data.radarId))
		: undefined);
	const expiredCount = $derived(
		data.view === 'Inbox' && typeof data.result.expired === 'number' ? data.result.expired : 0
	);
	const showExpiredToggle = $derived(
		data.view === 'Inbox' && (expiredCount > 0 || Boolean(data.includeExpired))
	);

	function handleWindowKeydown(e: KeyboardEvent) {
		if (e.key === 'Escape' && moreOpen) {
			e.preventDefault();
			moreOpen = false;
			summaryEl?.focus();
		}
	}

	function handleWindowClick(e: MouseEvent) {
		if (moreOpen && detailsEl && e.target instanceof Node && !detailsEl.contains(e.target)) {
			moreOpen = false;
		}
	}

	async function hideInspectedEvidence(itemId?: string) {
		dismissedInspectedForm = form;
		await tick();
		if (!itemId) return;
		const button = inspectButtonEls[itemId];
		if (button?.isConnected) {
			button.focus();
		}
	}

	const todayIso = new Date().toISOString().slice(0, 10);

	const link = (category?:string,id?:string) => category && id &&
		/^(agent|emails|documents|obsidian|code)$/.test(category) && /^[a-zA-Z0-9_-]+$/.test(id)
		? '/memories/'+category+'/'+id : null;
</script>

<svelte:window onkeydown={handleWindowKeydown} onclick={handleWindowClick} />
<svelte:head><title>{data.view} · Personal Hub</title></svelte:head>

<main id="main-content" tabindex="-1" class="mx-auto w-full max-w-5xl min-w-0">
	<header class="border-b border-surface-800 pb-5" in:fade={{ duration: reducedMotion ? 0 : 250 }}>
		<small class="block text-sm font-semibold uppercase tracking-widest text-primary-300">PERSONAL HUB</small>
		<h1 bind:this={pageHeadingEl} tabindex="-1" class="mt-3 text-3xl font-semibold tracking-tight text-surface-100 focus-visible:outline-2 focus-visible:outline-primary-400">{data.view}</h1>
		<nav aria-label="Personal workspace" class="relative mt-5 flex flex-wrap items-center gap-1">
			{#each data.views.slice(0,3) as v}
				<a href={'/personal?view='+v} aria-current={v===data.view?'page':undefined} class="btn min-h-11 px-2 text-sm sm:px-4 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400 {v===data.view ? 'preset-filled-primary-500' : 'preset-tonal'}">{v}</a>
			{/each}
			<details bind:this={detailsEl} bind:open={moreOpen} class="group sm:relative">
				<summary bind:this={summaryEl} class="btn min-h-11 cursor-pointer list-none gap-1.5 px-3 text-sm sm:px-4 [&::-webkit-details-marker]:hidden focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400 {activeOverflowView ? 'preset-filled-primary-500' : 'preset-tonal'}">
					<span>{activeOverflowView ?? 'More views'}</span>
					<svg aria-hidden="true" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" class="shrink-0 transition-transform duration-150 group-open:rotate-180">
						<path d="m6 9 6 6 6-6" />
					</svg>
				</summary>
				<div class="card preset-filled-surface-100-900 absolute left-0 top-full z-20 mt-1.5 w-56 max-w-full border border-surface-800 p-1.5 shadow-xl">
					{#each overflowViews as v}
						<a href={'/personal?view='+v} aria-current={v===data.view?'page':undefined} onclick={() => (moreOpen = false)} class="btn min-h-11 w-full justify-start px-3 text-sm focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400 {v===data.view ? 'preset-filled-primary-500' : 'hover:preset-tonal'}">{v}</a>
					{/each}
				</div>
			</details>
		</nav>
	</header>

	{#if form?.message}<p role="status" class="mt-8 border-l-2 border-primary-500 pl-4 text-sm text-surface-200" in:fade={{ duration: reducedMotion ? 0 : 200 }}>{form.message}</p>{/if}

	{#if form?.savedWorkId}
		<a class="mt-3 inline-block text-sm font-medium text-primary-300 hover:underline focus-visible:outline-2 focus-visible:outline-primary-400"
			href={'/personal?view=Today&work=' + encodeURIComponent(form.savedWorkId) + '#tracked-work'}>View saved work</a>
	{/if}

	{#if form?.trackedWork}
		<section aria-labelledby="tracked-work-created-heading" data-testid="tracked-work-created" class="mt-6 rounded-xl border border-surface-800 bg-surface-900/50 p-5" in:fly={{ y: reducedMotion ? 0 : 12, duration: reducedMotion ? 0 : 300 }}>
			<h2 id="tracked-work-created-heading" class="text-lg font-semibold tracking-tight text-surface-100">Tracked work created</h2>
			<p class="mt-2 text-sm text-surface-300">{form.trackedWork.title} · {form.trackedWork.kindLabel} · {form.trackedWork.status}</p>
			<p class="mt-3"><a href="/personal?view=Today" aria-label={contextualActionLabel('View in Today', form.trackedWork.title)} class="text-sm font-medium text-primary-300 underline-offset-4 hover:text-primary-200 hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400">View in Today <span aria-hidden="true">↗</span></a></p>
		</section>
	{/if}

	{#if data.workId}
		<a class="mt-6 inline-block text-sm font-medium text-primary-300 hover:underline" href="/personal?view=Today">← Back to all tracked work</a>
	{/if}
	{#if data.outcomes}
		<Outcomes data={data.outcomes} />
	{/if}

	{#if data.error}
		<p role="alert" class="mt-8 border-l-2 border-error-500 pl-4 text-sm leading-6 text-surface-200">This view is unavailable. Check the personal bridge and dashboard connection.</p>
	{:else if data.view==='Agents'}
		<section class="py-6" in:fly={{ y: reducedMotion ? 0 : 12, duration: reducedMotion ? 0 : 300 }}>
			<h2 class="mt-4 text-xl font-semibold tracking-tight text-surface-100">Personal bridge · past 30 days</h2>
			{#if data.result.outcomes}
				<dl class="mt-6 grid grid-cols-2 gap-5 sm:grid-cols-4">
					{#each [['saved_repeat','Explanations saved'],['accepted','Suggestions accepted'],['dismissed','Suggestions dismissed'],['completed','Work items completed']] as [key,label]}
						<div><dt class="text-sm text-surface-300">{label}</dt><dd class="text-2xl font-semibold">{data.result.outcomes[key] ?? '—'}</dd></div>
					{/each}
				</dl>
				<p class="mt-3 text-sm text-surface-300">Explanations saved are reported in Ask and included in helpful ratings.</p>
			{/if}
			<div class="mt-4 divide-y divide-surface-800 border-t border-surface-800">
				{#each data.result.items || [] as agent, i}
					<article class="py-10" in:fly={{ y: reducedMotion ? 0 : 12, duration: reducedMotion ? 0 : 300, delay: reducedMotion ? 0 : Math.min(i, 5) * 60 }}>
						<h3 class="text-lg font-semibold tracking-tight text-surface-100">{agent.name}</h3>
						<dl class="mt-8 grid grid-cols-2 gap-x-6 gap-y-8 sm:grid-cols-3 lg:grid-cols-4">
							{#each [['Calls',agent.calls],['Errors',agent.errors],['p95 latency (ms)',agent.p95_ms],['Result bytes',agent.bytes],['Adaptive recalls',agent.context_calls],['Abstentions',agent.abstained],['Helpful ratings',agent.helpful]] as metric}
								<div>
									<dt class="text-sm text-surface-300">{metric[0]}</dt>
									<dd class="mt-1 text-xl font-semibold text-surface-100">{metric[1] ?? '—'}</dd>
								</div>
							{/each}
						</dl>
						<details class="mt-10">
							<summary aria-label={contextualActionLabel('Tool activity', agent.name)} class="cursor-pointer text-sm font-medium text-primary-300 hover:text-primary-200 focus-visible:outline-2 focus-visible:outline-offset-4 focus-visible:outline-primary-400">Tool activity</summary>
							<div class="mt-4 space-y-2">
								{#each agent.actions || [] as entry}
									<p class="text-sm text-surface-300">{entry.tool}.{entry.action} · {entry.calls} calls · {entry.errors} errors</p>
								{/each}
							</div>
						</details>
					</article>
				{/each}
			</div>
		</section>
	{:else if data.view !== 'Outcomes'}
		{#if data.view==='Timeline'}
			<form method="GET" aria-label="Timeline filters" class="mt-6 flex flex-wrap items-center justify-between gap-3 rounded-lg border border-surface-800 bg-surface-900/60 px-4 py-3" in:fade={{ duration: reducedMotion ? 0 : 250 }}>
				<input type="hidden" name="view" value="Timeline"/>
				{#if data.timelineFilters?.person}<input type="hidden" name="person" value={data.timelineFilters.person}/>{/if}
				{#if data.timelineFilters?.project}<input type="hidden" name="project" value={data.timelineFilters.project}/>{/if}
				{#if data.timelineFilters?.query}<input type="hidden" name="query" value={data.timelineFilters.query}/>{/if}
				{#if data.timelineFilters?.category}<input type="hidden" name="category" value={data.timelineFilters.category}/>{/if}
				<div class="flex flex-wrap items-center gap-3">
					{#if data.timelineFilters?.person}
						<span class="badge preset-tonal-primary inline-flex items-center gap-1.5 px-2.5 py-1 text-xs font-medium">
							<span>Person: {data.timelineFilters.person}</span>
							<a href={buildTimelineHref(data.timelineFilters, 'person')} aria-label="Remove person filter" class="leading-none hover:text-surface-100 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400">×</a>
						</span>
					{/if}
					{#if data.timelineFilters?.project}
						<span class="badge preset-tonal-primary inline-flex items-center gap-1.5 px-2.5 py-1 text-xs font-medium">
							<span>Project: {data.timelineFilters.project}</span>
							<a href={buildTimelineHref(data.timelineFilters, 'project')} aria-label="Remove project filter" class="leading-none hover:text-surface-100 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400">×</a>
						</span>
					{/if}
					<div class="flex items-center gap-2">
						<label class="text-xs font-medium text-surface-300" for="timeline-as-of">As of</label>
						<input id="timeline-as-of" name="as_of" type="date" value={data.timelineFilters?.as_of || ''} class="input w-auto px-2.5 py-1 text-sm tabular-nums"/>
						{#if data.timelineFilters?.as_of}
							<a href={buildTimelineHref(data.timelineFilters, 'as_of')} aria-label="Clear As of date filter" class="text-xs font-medium text-surface-300 underline-offset-4 hover:text-surface-100 hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400">Clear</a>
						{/if}
					</div>
					<div class="flex items-center gap-2">
						<label class="text-xs font-medium text-surface-300" for="timeline-known-at">Known as of</label>
						<input id="timeline-known-at" name="known_at" type="date" value={data.timelineFilters?.known_at || ''} class="input w-auto px-2.5 py-1 text-sm tabular-nums"/>
						{#if data.timelineFilters?.known_at}
							<a href={buildTimelineHref(data.timelineFilters, 'known_at')} aria-label="Clear Known as of date filter" class="text-xs font-medium text-surface-300 underline-offset-4 hover:text-surface-100 hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400">Clear</a>
						{/if}
					</div>
				</div>
				<button type="submit" class="btn preset-filled-primary-500 min-h-9 px-4 text-sm">Apply</button>
			</form>

			{#if data.chronicle?.error}
				<p role="status" data-testid="chronicle-unavailable" class="mt-6 border-l-2 border-warning-400 pl-4 text-sm text-surface-300">
					Chronicle fact lineage is unavailable right now. Showing Atlas timeline records.
				</p>
			{:else if chronicleItems.length > 0 || data.chronicle?.asOf || data.chronicle?.knownAt}
				<section aria-labelledby="chronicle-lineage-heading" data-testid="chronicle-lineage" class="mt-6 rounded-xl border border-surface-800 bg-surface-900/50 p-5 sm:p-6" in:fly={{ y: reducedMotion ? 0 : 12, duration: reducedMotion ? 0 : 300 }}>
					<div class="space-y-1">
						<h2 id="chronicle-lineage-heading" class="text-lg font-semibold tracking-tight text-surface-100">Chronicle fact lineage</h2>
						<p class="text-sm text-surface-400 tabular-nums">{chronicleSubtitle}</p>
					</div>
					{#if chronicleItems.length > 0}
						<div class="mt-4 divide-y divide-surface-800">
							{#each chronicleItems as version}
								<article id={version.anchorId ?? undefined} class="space-y-2.5 py-4 first:pt-2 last:pb-0">
									<div class="flex flex-wrap items-center justify-between gap-2">
										<div class="flex flex-wrap items-center gap-2">
											<span class="badge {version.isCurrent ? 'preset-tonal-primary' : 'preset-tonal'} text-xs">{version.statusLabel}</span>
											{#if version.conflict}
												<span class="badge preset-tonal-warning text-xs">Conflict</span>
											{/if}
											<span class="text-xs text-surface-400 tabular-nums">{version.validityLabel}</span>
										</div>
										{#if version.sourceLinks.length > 0}
											<div class="flex flex-wrap items-center gap-3">
												{#each version.sourceLinks as source, idx}
													{@const sourceLinkLabel = idx === 0 && version.sourceLinks.length === 1 ? 'Open source' : source.label}
													<a href={source.href} aria-label={contextualActionLabel(sourceLinkLabel, version.heading)} class="text-xs font-medium text-primary-300 underline-offset-4 hover:text-primary-200 hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400">
														{sourceLinkLabel} <span aria-hidden="true">↗</span>
													</a>
												{/each}
											</div>
										{/if}
									</div>
									<h3 class="text-base font-medium tracking-tight text-surface-100 tabular-nums">{version.heading}</h3>
									{#if version.recordedLabel || version.supersedes || version.supersededBy}
										<p class="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-surface-400 tabular-nums">
											{#if version.recordedLabel}
												<span>{version.recordedLabel}</span>
											{/if}
											{#if version.recordedLabel && (version.supersedes || version.supersededBy)}
												<span aria-hidden="true" class="text-surface-500">•</span>
											{/if}
											{#if version.supersedes}
												<span>
													Supersedes
													{#if version.supersedes.href}
														<a href={version.supersedes.href} class="font-mono text-primary-300 underline-offset-4 hover:text-primary-200 hover:underline">{version.supersedes.id}</a>
													{:else}
														<span class="font-mono text-surface-300">{version.supersedes.id}</span>
													{/if}
												</span>
											{/if}
											{#if version.supersededBy}
												<span>
													Superseded by
													{#if version.supersededBy.href}
														<a href={version.supersededBy.href} class="font-mono text-primary-300 underline-offset-4 hover:text-primary-200 hover:underline">{version.supersededBy.id}</a>
													{:else}
														<span class="font-mono text-surface-300">{version.supersededBy.id}</span>
													{/if}
												</span>
											{/if}
										</p>
									{/if}
									{#if version.evidenceText}
										<blockquote class="max-w-3xl border-l-2 {version.isCurrent ? 'border-primary-500' : 'border-surface-700'} pl-4 text-sm leading-6 text-surface-300">
											{version.evidenceText}
										</blockquote>
									{/if}
								</article>
							{/each}
						</div>
					{:else}
						<p class="mt-4 text-sm text-surface-400">{formatChronicleEmptyMessage(data.chronicle?.asOf, data.chronicle?.knownAt)}</p>
					{/if}
				</section>
			{/if}

			<h2 class="mt-8 mb-3 text-lg font-semibold tracking-tight text-surface-100">Atlas timeline</h2>
		{/if}
		{#if data.view==='Library'}
			<form method="GET" class="flex flex-col gap-3 py-10 sm:flex-row sm:items-center" in:fade={{ duration: reducedMotion ? 0 : 250 }}>
				<input type="hidden" name="view" value="Library"/>
				<input class="input min-w-0 flex-1 text-sm" name="query" aria-label="Filter sources" placeholder="Filter titles and excerpts"/>
				<select class="select text-sm sm:w-auto" name="category" aria-label="Source type">
					<option value="">All sources</option>
					{#each ['agent','code','documents','obsidian','emails','contacts','calendar'] as category}
						<option value={category}>{category}</option>
					{/each}
				</select>
				<button class="btn preset-filled-primary-500 w-full text-sm sm:w-auto">Filter</button>
			</form>
		{/if}
		{#if data.view==='Ask'||data.view==='Research'}
			<form method="POST" use:enhance={enhanceAskOrWatch} class="flex flex-col gap-3 {data.view==='Ask' ? 'pt-8 pb-5' : 'py-10'} sm:flex-row sm:items-center" in:fade={{ duration: reducedMotion ? 0 : 250 }}>
				<input type="hidden" name="intent" value={data.view==='Ask'?'ask':'watch'}/>
				<input class="input min-w-0 flex-1 text-sm" aria-label="Search terms" name="query" value={askQuery} placeholder="Search your indexed sources" maxlength="500" required/>
				{#if data.view==='Ask'}
					<label class="flex min-h-11 cursor-pointer items-center gap-2 text-sm whitespace-nowrap text-surface-200 select-none">
						<input id="ask-explain" type="checkbox" class="checkbox" name="explain" value="true" checked={askExplain}/>
						<span>Explain ranking</span>
					</label>
				{/if}
				{#if data.view==='Research'}
					<select class="select text-sm sm:w-auto" name="days" aria-label="Frequency"><option value="7">Weekly</option><option value="1">Daily</option></select>
				{/if}
				<button class="btn preset-filled-primary-500 w-full text-sm sm:w-auto">{data.view==='Ask'?'Search':'Watch topic'}</button>
			</form>
		{/if}
		{#if activeAnswer?.partial}<p class="mb-4 border-l-2 border-warning-400 pl-4 text-sm text-surface-300">Some sources did not respond.</p>{/if}
		{#if data.view==='Ask' && hasDiagnostics}
			<div class="flex flex-wrap items-center justify-between gap-3 pb-4" data-testid="ask-diagnostics">
				{#if diagnosticsSummaryText}
					<p class="text-xs text-surface-400 tabular-nums sm:text-sm">{diagnosticsSummaryText}</p>
				{/if}
				{#if (recallDiagnostics?.warnings.length ?? 0) > 0 || (recallDiagnostics?.drops?.length ?? 0) > 0 || (focusDiagnostics?.drops?.length ?? 0) > 0}
					<div class="flex flex-wrap items-center gap-2">
						{#each recallDiagnostics?.warnings ?? [] as warning}
							<span class="badge preset-tonal-warning">{warning}</span>
						{/each}
						{#each recallDiagnostics?.drops ?? [] as drop}
							<span class="badge {drop.tone === 'warning' ? 'preset-tonal-warning' : 'preset-tonal'} tabular-nums">{drop.label}</span>
						{/each}
						{#each focusDiagnostics?.drops ?? [] as drop}
							<span class="badge preset-tonal tabular-nums">{drop.label}</span>
						{/each}
					</div>
				{/if}
			</div>
		{/if}
		{#if data.view==='Inbox'}
			{#if data.radarId && !radarTarget}
				<p class="my-4 border-l-2 border-warning-400 pl-3 text-sm text-surface-300" role="status">
					The linked suggestion is outside this Inbox view. It may already have been reviewed or expired.
				</p>
			{/if}
			<div class="flex flex-wrap items-center justify-between gap-3 pb-4">
				<p class="text-sm leading-6 text-surface-300" data-testid="radar-inbox-intro">Radar suggestions need your review. Accepting creates tracked work in Today; dismissing creates nothing.</p>
				{#if showExpiredToggle}
					<div class="flex flex-wrap items-center gap-3 text-sm" data-testid="radar-expired-controls">
						<span class="text-surface-400 tabular-nums">{expiredCount} expired {expiredCount === 1 ? 'suggestion' : 'suggestions'}</span>
						{#if data.includeExpired}
							<a href="/personal?view=Inbox" class="font-medium text-primary-300 underline-offset-4 hover:text-primary-200 hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400">Hide expired</a>
						{:else}
							<a href="/personal?view=Inbox&include_expired=true" class="font-medium text-primary-300 underline-offset-4 hover:text-primary-200 hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400">Show expired</a>
						{/if}
					</div>
				{/if}
			</div>
		{/if}
		{#if data.view === 'Today'}
			{#if data.outcomes && !data.workId}
				<WorkEditor requestId={data.outcomes.requestId} draft={form?.workDraft} />
			{/if}
			<details id="tracked-work" open={Boolean(data.workId || inspectedWork || form?.workDraft?.id || form?.savedWorkId || form?.editWorkId || !data.outcomes?.page)} class="border-t border-surface-800">
				<summary bind:this={trackedWorkSummaryEl} class="cursor-pointer py-5 font-semibold text-surface-100 focus-visible:outline-2 focus-visible:outline-primary-400">
					Tracked work
					{#if typeof data.result.unresolved === 'number'}
						<span class="ml-2 text-sm font-normal text-surface-300" data-testid="today-unresolved">{data.result.unresolved} unresolved tracked work {data.result.unresolved === 1 ? 'item' : 'items'}</span>
					{/if}
				</summary>
				{@render items()}
			</details>
		{:else}
			{@render items()}
		{/if}
		{#snippet items()}
		<div class="divide-y divide-surface-800 border-t border-surface-800">
			{#each (data.view==='Ask'?activeAnswer?.results:data.result.items) || [] as item, i (data.view === 'Ask' ? `Ask:${i}` : item.id ? `${data.view}:${item.id}` : `${data.view}:${i}`)}
				{@const href=link(item.category,item.id)}
				{@const date=(item.recorded_at || item.occurred_at)?.slice(0,10)}
				{@const meta=[item.category || item.kind || item.actor,date,item.status].filter(Boolean).join(' · ')}
				{@const scoreSummary=data.view==='Ask' && item.explanation ? resolveRowScore({category:item.category ?? '',id:item.id,explanation:item.explanation}) : null}
				{@const itemHeading=item.name || item.title || item.query || item.summary || item.body?.name}
				{@const itemLabel=item.name?.trim() || item.title?.trim() || item.query?.trim() || item.summary?.trim() || item.body?.name?.trim() || item.id?.trim() || `item ${i + 1}`}
				{@const itemHeadingId=`personal-item-${toDomIdSlug(item.id || itemLabel, i)}-title`}
				{@const itemDueLabel=data.view==='Today' ? dueDateLabel(item.due_date, todayIso) : null}
				{@const itemDraft=data.view==='Inbox' ? draftTrackedWork({kind:item.kind, title:itemHeading, evidence:item.evidence}) : null}
				{@const editable = data.view === 'Today' && item.version && isWorkEditable(item.status)}
				{@const isInspected=Boolean(data.view==='Today' && inspectedWork && item.id && inspectedWork.id === item.id)}
				{@const evidencePanelId=`today-evidence-panel-${toDomIdSlug(item.id || itemLabel, i)}`}
				<article id={item === radarTarget ? 'radar-' + data.radarId : undefined}
					class="scroll-mt-4 py-10 target:border-l-2 target:border-primary-400 target:pl-4" in:fly={{ y: reducedMotion ? 0 : 12, duration: reducedMotion ? 0 : 300, delay: reducedMotion ? 0 : Math.min(i, 5) * 60 }}>
					{#if meta || item.provenance || scoreSummary?.label || (data.view === 'Inbox' && item.expired)}
						<div class="flex flex-wrap items-center justify-between gap-2">
							<div class="flex min-w-0 flex-wrap items-center gap-x-2.5 gap-y-1">
								{#if meta}<span class="badge preset-tonal-primary max-w-full text-left text-sm leading-6 tabular-nums">{meta}</span>{/if}
								{#if data.view === 'Inbox' && item.expired}<span class="badge preset-tonal-warning text-xs" data-testid="radar-expired-badge">Expired</span>{/if}
								{#if item.provenance}<span class="max-w-full truncate text-sm text-surface-300" title={item.provenance}>{item.provenance}</span>{/if}
							</div>
							{#if scoreSummary?.label}
								<div class="flex items-center gap-2">
									{#if scoreSummary.badge}
										<span class="badge {scoreSummary.badgeTone === 'hybrid' ? 'preset-tonal-primary' : 'preset-tonal-surface'}">{scoreSummary.badge}</span>
									{/if}
									<span class="text-sm text-surface-300 tabular-nums">{scoreSummary.label}</span>
								</div>
							{/if}
						</div>
					{/if}
					<svelte:element this={data.view === 'Timeline' ? 'h3' : 'h2'} id={itemHeadingId} class="mt-4 text-lg font-semibold leading-snug tracking-tight text-surface-100">{itemHeading}</svelte:element>
					{#if item.name && (data.view==='People' || data.view==='Projects')}
						<p class="mt-3"><a href={'/personal?view=Timeline&'+(data.view==='People'?'person':'project')+'='+encodeURIComponent(item.name)} aria-label={contextualActionLabel(`View timeline · ${item.source_count ?? ''} sources`, item.name)} class="text-sm font-medium text-primary-300 underline-offset-4 hover:text-primary-200 hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400">View timeline · {item.source_count} sources</a></p>
					{/if}
					{#if item.projects?.length || item.people?.length}
						<p class="mt-3 text-sm text-surface-300">{[...(item.projects || []), ...(item.people || [])].join(' · ')}</p>
					{/if}
					{#if data.view === 'Today'}
						{#each data.outcomes?.page?.items.filter(update => update.work_id === item.id) ?? [] as update}
							<a href={findingUrl(update.id)} class="mt-2 block border-l-2 border-primary-400 pl-3 text-sm text-primary-300 hover:underline focus-visible:outline-2 focus-visible:outline-primary-400">Update · {update.title}</a>
						{/each}
					{/if}
					{#if data.view==='Today' && (item.version || item.id)}
						<form method="POST" use:enhance={enhanceTodayWorkForm} class="my-3 flex flex-wrap gap-2">
							<input type="hidden" name="id" value={item.id}/>
							{#if item.version}
								<input type="hidden" name="version" value={item.version}/>
								<button type="button" class="btn preset-tonal" aria-label={contextualActionLabel('Draft follow-up', itemLabel)}
									onclick={() => goto('/mail#compose', {state:{followUp:followUpMessage(item)}})}>Draft follow-up</button>
								{#if editable}
									<button bind:this={finishButtonEls[item.id]} name="intent" value="finish" class="btn preset-tonal-success" aria-label={contextualActionLabel('Mark complete', itemLabel)}>Mark complete</button>
								{/if}
							{/if}
							{#if item.id}
								<button
									bind:this={inspectButtonEls[item.id]}
									name="intent"
									value="inspect"
									class="btn {isInspected ? 'preset-tonal-primary' : 'preset-tonal'}"
									aria-expanded={isInspected}
									aria-controls={isInspected ? evidencePanelId : undefined}
									aria-label={contextualActionLabel('Inspect evidence', itemLabel)}
									onclick={(event) => {
										if (isInspected) {
											event.preventDefault();
											void hideInspectedEvidence(item.id);
										}
									}}
								>Inspect evidence</button>
							{/if}
						</form>
					{/if}
					{#if data.view==='Today' && (item.next_step || itemDueLabel || item.owner)}
						<p class="mt-3 text-sm text-surface-300" data-testid="today-follow-through">
							{#if item.next_step}<span>Next step: {item.next_step}</span>{/if}
							{#if item.next_step && (itemDueLabel || item.owner)}<span aria-hidden="true"> · </span>{/if}
							{#if itemDueLabel}<span>{itemDueLabel}{item.due_date ? ` (${item.due_date.slice(0, 10)})` : ''}</span>{/if}
							{#if itemDueLabel && item.owner}<span aria-hidden="true"> · </span>{/if}
							{#if item.owner}<span>Owner: {item.owner}</span>{/if}
						</p>
					{/if}
					{#if editable && data.outcomes}
						<WorkEditor {item} requestId={data.outcomes.requestId} draft={form?.workDraft} />
					{/if}
					{#if isInspected && inspectedWork}
						<section
							id={evidencePanelId}
							aria-label={contextualActionLabel('Supporting evidence', itemLabel)}
							data-testid="today-evidence-panel"
							class="mt-4 space-y-2.5 rounded-lg border border-surface-800 bg-surface-900/50 p-4"
						>
							<div class="flex items-center justify-between gap-2">
								<h3 class="text-xs font-medium text-surface-300">Supporting evidence</h3>
								<button
									type="button"
									onclick={() => void hideInspectedEvidence(item.id)}
									aria-label={contextualActionLabel('Hide supporting evidence', itemLabel)}
									class="text-xs font-medium text-surface-400 hover:text-surface-100 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400"
								>
									Hide
								</button>
							</div>
							{#if inspectedWork.error}
								<p class="text-sm text-surface-300" data-testid="today-evidence-error">{inspectedWork.error}</p>
							{:else}
								{#if inspectedWork.description}
									<p class="text-sm leading-6 text-surface-300" data-testid="today-evidence-description">{inspectedWork.description}</p>
								{/if}
								{#if inspectedWork.evidencePointers.length > 0}
									<ul class="space-y-1.5" data-testid="today-evidence-links">
										{#each inspectedWork.evidencePointers as source}
											<li>
												<a
													href={source.href}
													aria-label={contextualActionLabel(source.label, itemLabel)}
													class="inline-flex items-center gap-1 text-sm font-medium text-primary-300 underline-offset-4 hover:text-primary-200 hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400"
												>
													<span>{source.label}</span>
													<span aria-hidden="true">↗</span>
												</a>
											</li>
										{/each}
									</ul>
								{:else}
									<p class="text-sm text-surface-400" data-testid="today-evidence-empty">No supporting sources are attached to this work item.</p>
								{/if}
							{/if}
						</section>
					{/if}
					{#if item.text}<p class="mt-4 max-w-3xl text-sm leading-7 text-surface-300">{item.text.slice(0,360)}</p>{/if}
					{#if href}<p class="mt-5"><a href={href} aria-label={contextualActionLabel('Open source', itemHeading)} class="text-sm font-medium text-primary-300 underline-offset-4 hover:text-primary-200 hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400">Open source <span aria-hidden="true">↗</span></a></p>{/if}
					{#if data.view==='Ask' && item.explanation}
						{@const breakdownMetrics = formatScoreBreakdown(item.explanation)}
						<details class="group mt-3">
							<summary aria-label={contextualActionLabel('Score breakdown', itemLabel)} class="btn preset-tonal min-h-11 w-fit cursor-pointer list-none px-3 text-sm [&::-webkit-details-marker]:hidden focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400">
								<span aria-hidden="true" class="group-open:hidden">▸</span>
								<span aria-hidden="true" class="hidden group-open:inline">▾</span>
								Score breakdown
							</summary>
							<dl class="card preset-tonal-surface mt-3 grid grid-cols-2 gap-3 p-4 {breakdownMetrics.length > 5 ? 'sm:grid-cols-3 lg:grid-cols-[repeat(5,minmax(0,1fr))_auto]' : 'sm:grid-cols-5'}">
								{#each breakdownMetrics as metric}
									<div>
										<dt class="text-xs tracking-wide text-surface-400 uppercase">{metric.label}</dt>
										<dd class="text-sm tabular-nums {metric.tone === 'warning' ? 'font-semibold text-warning-300' : metric.highlight ? 'font-semibold text-primary-300' : 'text-surface-100'}">{metric.value}</dd>
									</div>
								{/each}
							</dl>
						</details>
					{/if}
					{#if item.evidence && !Array.isArray(item.evidence)}
						<p class="mt-4 text-sm text-surface-300">{item.evidence.signals.map(s=>s.replaceAll('_',' ')).join(' · ')}
							{item.evidence.plan_age_days ? ' · '+item.evidence.plan_age_days+' days old' : ''}</p>
					{/if}
					{#each (Array.isArray(item.evidence) ? item.evidence : item.results || []) as proof}
						{@const source=link(proof.category,proof.id)}
						<blockquote class="mt-5 max-w-3xl border-l-2 border-primary-500 pl-4 text-sm leading-7 text-surface-300">{proof.excerpt}</blockquote>
						{#if source}<p class="mt-2"><a href={source} aria-label={contextualActionLabel('View evidence', ['title' in proof && typeof proof.title === 'string' ? proof.title : undefined, proof.excerpt, itemHeading])} class="text-sm font-medium text-primary-300 underline-offset-4 hover:text-primary-200 hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400">View evidence <span aria-hidden="true">↗</span></a></p>{/if}
					{/each}
					{#if item.body}
						<p class="mt-5 text-sm text-surface-300">{item.body.operation} · {item.body.root} / {item.body.name}</p>
						<!-- svelte-ignore a11y_no_noninteractive_tabindex -->
						<pre tabindex="0" role="region" aria-label={item.body.name ? `Proposed file change for ${item.body.name}` : 'Proposed file change preview'} class="mt-3 max-h-96 overflow-auto whitespace-pre-wrap break-words bg-surface-900 p-5 text-sm leading-6 text-surface-200 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400">{item.body.content}</pre>
					{/if}
					{#if ['Inbox','Approvals','Research'].includes(data.view)}
						<form method="POST" use:enhance={enhanceTriageForm} aria-labelledby={itemHeadingId} class="mt-6 flex flex-wrap gap-2">
							<input type="hidden" name="id" value={item.id}/>
							{#if data.view==='Research'}
								<button bind:this={triageActionButtonEls[item.id]} name="intent" value="stop" aria-label="Stop watching {itemLabel}" class="btn preset-tonal text-sm">Stop watching</button>
							{:else if data.view==='Approvals'}
								<input type="hidden" name="intent" value="change"/>
								<button bind:this={triageActionButtonEls[item.id]} name="decision" value="approve" aria-label="Apply change for {itemLabel}" class="btn preset-filled-primary-500 text-sm">Apply change</button><button name="decision" value="reject" aria-label="Reject {itemLabel}" class="btn preset-tonal text-sm">Reject</button>
							{:else}
								<input type="hidden" name="intent" value="review"/>
								{#if itemDraft}
									<div class="basis-full rounded-lg border border-surface-800 bg-surface-900/50 p-4" data-testid="radar-draft-work">
										<p class="text-sm font-medium text-surface-100">Draft tracked work</p>
										<p class="mt-1 text-sm text-surface-400">Nothing is created until you accept.</p>
										<dl class="mt-3 grid grid-cols-2 gap-3 sm:grid-cols-4">
											<div>
												<dt class="text-xs tracking-wide text-surface-400 uppercase">Kind</dt>
												<dd class="text-sm text-surface-100">{itemDraft.kindLabel}</dd>
											</div>
											<div>
												<dt class="text-xs tracking-wide text-surface-400 uppercase">Status</dt>
												<dd class="text-sm text-surface-100">{itemDraft.statusLabel}</dd>
											</div>
											<div class="col-span-2">
												<dt class="text-xs tracking-wide text-surface-400 uppercase">Title</dt>
												<dd class="text-sm text-surface-100">{itemDraft.title}</dd>
											</div>
										</dl>
										{#if item.revision}<input name="revision" type="hidden" value={item.revision} />{/if}
										<div class="mt-4 grid gap-3 border-t border-surface-800 pt-4 text-sm sm:grid-cols-3">
											<label>Direction
												<select class="select mt-1.5" name="direction" value={item.direction === 'waiting' ? 'waiting' : 'mine'}>
													<option value="mine">My action</option>
													<option value="waiting">Waiting on others</option>
												</select>
											</label>
											<label>Owner
												<input class="input mt-1.5" name="owner" maxlength="120" value={item.owner ?? ''} placeholder="Use direction default" />
											</label>
											<label>Due date
												<input class="input mt-1.5" name="due_date" type="date" value={item.due_date?.slice(0,10) ?? ''} />
											</label>
											<label class="sm:col-span-3">Next step
												<textarea class="textarea mt-1.5" name="next_step" maxlength="1000" rows="2" value={item.next_step || itemDraft.title.slice(0,500)}></textarea>
											</label>
										</div>
										{#if itemDraft.evidencePointers.length > 0}
											<p class="mt-3 text-xs text-surface-400">Evidence: {itemDraft.evidencePointers.join(' · ')}</p>
										{/if}
									</div>
								{/if}
								<button bind:this={triageActionButtonEls[item.id]} name="decision" value="accept" aria-label="Accept as tracked work for {itemLabel}" class="btn preset-filled-primary-500 text-sm">Accept as tracked work</button><button name="decision" value="dismiss" formnovalidate aria-label="Dismiss {itemLabel}" class="btn preset-tonal text-sm">Dismiss</button>
							{/if}
						</form>
					{/if}
				</article>
			{:else}
				{#if data.view!=='Ask'||activeAnswer}
					<div class="py-12 space-y-2">
						<p class="text-sm text-surface-300">{data.view==='Ask'?'No matching excerpts. Try different terms.':'Nothing here yet.'}</p>
						{#if data.view==='Ask' && activeDropLabels.length > 0}
							<p class="text-sm text-warning-300" data-testid="ask-drop-hint">Filtered candidates: {activeDropLabels.join(' · ')}.</p>
						{/if}
					</div>
				{/if}
			{/each}
		</div>
		{/snippet}
		{#if data.view==='Ask' && activeAnswer}
			<form method="POST" use:enhance={enhancePersonalForm} class="border-t border-surface-800 py-8">
				<input type="hidden" name="intent" value="rate"/><input type="hidden" name="id" value={activeAnswer.id}/>
				<fieldset class="border-0 p-0">
					<legend class="mb-2 text-sm font-medium text-surface-300">Rate this answer</legend>
					<div class="flex flex-wrap gap-2">
						{#each ['helpful','saved_repeat','missed','irrelevant','stale'] as rating}<button name="rating" value={rating} class="btn preset-tonal text-sm">{rating==='saved_repeat' ? 'Saved me repeating myself' : rating}</button>{/each}
					</div>
				</fieldset>
			</form>
		{/if}
	{/if}
</main>
