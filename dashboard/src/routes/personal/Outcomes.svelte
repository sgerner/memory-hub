<script lang="ts">
	import { enhance } from '$app/forms';
	import { invalidate } from '$app/navigation';
	import { navigating } from '$app/state';
	import { fly } from 'svelte/transition';
	import { prefersReducedMotion } from 'svelte/motion';
	import { contextualActionLabel } from '$lib/a11y-links';
	import { createPersonalEnhancer } from '$lib/personal-enhance';
	import { SvelteSet } from 'svelte/reactivity';
	import Icon from '$lib/Icon.svelte';
	import Watches from './Watches.svelte';
	import OutcomeSources from './OutcomeSources.svelte';
	import CoverageMetrics from './CoverageMetrics.svelte';
	import { outcomeUrl, timestamp, type CoverageStatus, type OutcomePage } from './outcomes';

	let { data }: { data: OutcomePage } = $props();
	const HIDE_OUTCOME_EVENTS = new Set(['done', 'snooze', 'dismiss', 'irrelevant']);
	let hiddenIds = new SvelteSet<string>();
	const today = $derived(data.section === 'today');
	const detail = $derived(data.section === 'detail');
	const canOptimisticallyHide = $derived(today || data.section === 'open');
	const enhancePersonalForm = createPersonalEnhancer({
		invalidate,
		onSubmit: ({ intent, event, formData }) => {
			if (!canOptimisticallyHide) return;
			if (intent === 'outcomeMark' && HIDE_OUTCOME_EVENTS.has(event)) {
				const id = String(formData.get('id') ?? '').trim();
				if (id) hiddenIds.add(id);
			}
		},
		onResult: ({ intent, event, formData, resultType }) => {
			if (intent !== 'outcomeMark') return;
			const id = String(formData.get('id') ?? '').trim();
			if (!id) return;
			if (event === 'reopen' && resultType === 'success') {
				hiddenIds.delete(id);
				return;
			}
			if (!HIDE_OUTCOME_EVENTS.has(event)) return;
			// Roll back on failure/error. On success, keep 'irrelevant' hidden even if a
			// response still contains it; reopen clears it if the user restores it.
			if (resultType === 'failure' || resultType === 'error') {
				hiddenIds.delete(id);
			} else if (resultType === 'success' && event !== 'irrelevant') {
				hiddenIds.delete(id);
			}
		}
	});
	const duration = $derived(prefersReducedMotion.current ? 0 : 180);
	const isNavigating = $derived(navigating.to?.url.pathname === '/personal');
	const coverageFeeds = $derived(data.summary?.coverage ?? []);
	const feeds = $derived(data.coverage ?? data.summary?.coverage ?? []);
	const visibleItems = $derived(
		data.page ? data.page.items.filter((item) => !hiddenIds.has(item.id)) : []
	);
	const showAllHref = $derived.by(() => {
		const params = new URLSearchParams({ view: 'Outcomes', section: data.section, limit: '100' });
		if (data.feed) params.set('feed', data.feed);
		return `/personal?${params.toString()}`;
	});
	const sections = [['open','Open'], ['all','All updates'], ['watches','Watches'], ['coverage','Coverage']];
	const heading = $derived(today ? 'Needs attention' : detail ? 'Review update' : data.section === 'all' ? 'All updates' : 'Open updates');
	const link = 'inline-flex min-h-10 items-center gap-1 text-sm font-medium text-primary-300 underline underline-offset-4 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400';

	function status(feed?: CoverageStatus) {
		if (!feed) return 'Unknown';
		if (feed.state !== 'ok') return feed.state;
		return feed.checked > data.now - 7200 ? 'Current' : 'Stale';
	}
</script>

<div class="my-6 space-y-5 [overflow-wrap:anywhere]">
	{#if !today}
		<nav class="flex flex-wrap gap-x-5 border-b border-surface-800" aria-label="Outcome views">
			{#each sections as [key,label]}
				<a href={outcomeUrl + '&section=' + key} aria-current={data.section === key ? 'page' : undefined}
					class="inline-flex min-h-11 items-center border-b-2 text-sm font-medium hover:text-primary-200 focus-visible:outline-2 focus-visible:outline-primary-400 {data.section === key ? 'border-primary-400 text-primary-300' : 'border-transparent text-surface-300'}">{label}</a>
			{/each}
		</nav>
	{/if}

	{#if data.section === 'watches'}
		<Watches watches={data.watches} requestId={data.requestId} />
	{:else if data.section === 'coverage'}
		<section aria-labelledby="coverage-heading" in:fly={{y:8,duration}}>
			<h2 id="coverage-heading" class="text-xl font-semibold tracking-tight">Source coverage</h2>
			<p class="mt-2 text-sm leading-6 text-surface-300">Checks older than two hours are stale. A partial or offline feed can leave earlier updates open.</p>
			{#if !data.summary}
				<p role="status" class="my-5 text-sm text-warning-300">Coverage is unavailable.</p>
			{:else}
				<div class="mt-5 divide-y divide-surface-800 border-y border-surface-800">
					{#each coverageFeeds as feed}
						<article class="py-4 text-sm text-surface-300">
							<div class="flex flex-wrap items-center justify-between gap-2">
								<h3 class="text-base font-semibold text-surface-100 capitalize">{feed.feed === 'accounting' ? 'Farin accounting' : feed.feed}</h3>
								<span class="badge capitalize {status(feed) === 'Current' ? 'preset-tonal-success' : 'preset-tonal-warning'}">{status(feed)}</span>
							</div>
							<div class="mt-2 flex flex-wrap gap-x-6 gap-y-1 tabular-nums">
								<span>Checked · {timestamp(feed.checked)}</span>
								<span>Last full check · {timestamp(feed.verified)}</span>
							</div>
							{#if feed.reason}<p class="mt-2">{feed.reason}</p>{/if}
							<CoverageMetrics {feed} />
						</article>
					{:else}
						<p class="py-5 text-sm text-surface-300">No source checks reported yet.</p>
					{/each}
				</div>
				<h3 class="mt-6 text-base font-semibold">Activity · last {data.summary.days} days</h3>
				<dl class="mt-3 grid grid-cols-2 gap-4 sm:grid-cols-4">
					{#each Object.entries(data.summary.events ?? {}) as [key,count]}
						<div><dt class="text-sm text-surface-300 capitalize">{key.replaceAll('_',' ')}</dt><dd class="text-xl tabular-nums">{count}</dd></div>
					{:else}
						<div class="col-span-full text-sm text-surface-300"><dt>Recorded actions</dt><dd>None</dd></div>
					{/each}
				</dl>
			{/if}
		</section>
	{:else}
		<section aria-labelledby="outcome-heading">
			<div class="flex flex-wrap items-center justify-between gap-x-4 gap-y-1">
				<h2 id="outcome-heading" class="text-xl font-semibold tracking-tight text-surface-100">{heading}</h2>
				{#if today}
					<div class="flex flex-wrap items-center gap-x-5">
						<a href={outcomeUrl + '&section=watches'} class={link}>
							{data.proposedCount ? data.proposedCount + (data.proposedCount === 1 ? ' watch' : ' watches') + ' awaiting approval' : 'Manage watches'}
						</a>
						<a class={link} href={outcomeUrl}>View outcomes <Icon name="arrow" size={16} /></a>
					</div>
				{:else if !detail && feeds.length}
					<form method="GET" class="flex w-full flex-wrap items-center gap-2 sm:w-auto">
						<input type="hidden" name="view" value="Outcomes" />
						<input type="hidden" name="section" value={data.section} />
						<div class="flex w-full min-w-0 flex-col gap-1 sm:w-auto sm:flex-row sm:items-center sm:gap-2">
							<label for="outcomes-feed" class="text-xs whitespace-nowrap text-surface-300">Feed</label>
							<select id="outcomes-feed" class="select min-h-10 w-full min-w-0 text-sm sm:w-auto" name="feed" value={data.feed}>
								<option value="">All feeds</option>
								{#each feeds as feed}<option value={feed.feed}>{feed.feed}</option>{/each}
							</select>
						</div>
						<button class="btn preset-tonal min-h-10 text-sm">Filter</button>
					</form>
				{/if}
			</div>
			{#if !data.page}
				<p role="status" class="mt-3 border-l-2 border-warning-400 pl-4 text-sm text-surface-300">{detail ? 'This update is no longer available.' : 'Updates are unavailable. Check the personal bridge.'}</p>
			{:else}
				{#if data.page.total > data.page.items.length}
					<p class="mt-1 flex flex-wrap items-center gap-x-3 text-sm text-surface-300">
						<span>Showing {visibleItems.length} of {data.page.total} updates.</span>
						{#if !today && !detail && data.page.items.length < 100}
							<a class={link} href={showAllHref}>Show all</a>
						{/if}
					</p>
				{/if}
				{#if !detail && (!feeds.length || feeds.some(feed => status(feed) !== 'Current'))}
					<a class={link} href={outcomeUrl + '&section=coverage'}>
						<Icon name="activity" size={16} />
						{feeds.length ? 'Some sources have limited coverage' : 'Source coverage is unknown'}
					</a>
				{/if}
				<div class="mt-3 divide-y divide-surface-800 rounded-xl border border-surface-800 bg-surface-900/40 transition-opacity duration-150 {isNavigating ? 'opacity-60' : ''}" aria-busy={isNavigating}>
					{#each visibleItems as item (item.id)}
						{@const coverage = item.coverage ? (item.coverage === 'ok' ? 'Current' : item.coverage) : status(feeds.find(feed => feed.feed === item.feed))}
						{@const snoozed = item.quiet_until > data.now && !item.disposition}
						<article class="min-w-0 space-y-2.5 p-4 sm:px-6 sm:py-5">
							<div class="flex flex-wrap items-center gap-2 text-xs text-surface-300">
								<span class="badge preset-tonal-primary capitalize">{item.feed}</span>
								{#if item.priority === 5}<span class="badge preset-tonal-warning">High priority</span>{/if}
								{#if coverage !== 'Current'}<span class="badge preset-tonal-warning">Coverage · {coverage}</span>{/if}
								{#if item.state !== 'ready'}<span class="badge preset-tonal capitalize">{item.state}</span>{/if}
								{#if item.disposition}<span class="badge preset-tonal capitalize">{item.disposition === 'dismiss' ? 'dismissed' : item.disposition}</span>{/if}
								{#if snoozed}<span>Snoozed until {timestamp(item.quiet_until)}</span>{/if}
								{#if item.project}<span>{item.project}</span>{/if}
								{#if item.due_date}<span class="font-medium text-surface-100">Due <time datetime={item.due_date}>{item.due_date}</time></span>{/if}
							</div>
							<h3 class="text-lg leading-snug font-semibold tracking-tight text-surface-100">{item.title}</h3>
							<p class="max-w-3xl text-sm leading-6 text-surface-300">{item.reason}</p>
							{#if item.next_step}
								<p class="border-l-2 border-primary-400 pl-3 text-sm leading-6 text-surface-100">{item.next_step}</p>
							{/if}
							{#if item.prepared}
								<details class="rounded-lg bg-surface-950/70 px-4 text-sm">
									<summary class="cursor-pointer py-3 font-medium text-primary-300 focus-visible:outline-2 focus-visible:outline-primary-400"
										aria-label={contextualActionLabel('Review prepared text',item.title)}>Review prepared text</summary>
									<p class="pb-3 text-surface-300">Check against the sources before use. Nothing has been sent or applied.</p>
									<blockquote class="pb-4 leading-6 whitespace-pre-wrap text-surface-100">{item.prepared}</blockquote>
								</details>
							{/if}
							<div class="flex flex-wrap items-center gap-x-5 gap-y-1">
								<OutcomeSources title={item.title} evidence={item.evidence} feed={item.feed} workId={item.work_id}
									watchId={item.watch_id} watchTitle={item.watch_title ?? undefined} />
								{#if !detail}
									<form method="POST" use:enhance={enhancePersonalForm}>
										<input type="hidden" name="intent" value="outcomeMark" />
										<input type="hidden" name="id" value={item.id} />
										<input type="hidden" name="revision" value={item.revision} />
										<button class={link} name="event" value="opened" aria-label={contextualActionLabel('Details and history',item.title)}>Details and history</button>
									</form>
								{:else}
									{#if coverage !== 'Current'}<a class={link} href={outcomeUrl + '&section=coverage'}>Check coverage</a>{/if}
									{#if item.changed}<span class="text-sm text-surface-300">Updated · {timestamp(item.changed)}</span>{/if}
								{/if}
							</div>
							{#if !item.disposition}
								<form method="POST" use:enhance={enhancePersonalForm} aria-label={contextualActionLabel('Review update',item.title)} class="flex flex-wrap items-center gap-2">
									<input type="hidden" name="intent" value="outcomeMark" />
									<input type="hidden" name="id" value={item.id} />
									<input type="hidden" name="revision" value={item.revision} />
									{#if item.state === 'ready'}
										<button name="event" value="done" class="btn preset-tonal-success min-h-10 text-sm" aria-label={contextualActionLabel('Done with update',item.title)}>Done with update</button>
										<div class="flex items-center rounded-lg bg-surface-800/70">
											<button name="event" value="snooze" class="btn min-h-10 px-3 text-sm hover:preset-tonal" aria-label={contextualActionLabel('Snooze',item.title)}>Snooze</button>
											<select name="hours" aria-label={contextualActionLabel('Snooze duration',item.title)} class="select min-h-10 w-auto text-sm">
												<option value="1">1 hour</option>
												<option value="24" selected>1 day</option>
												<option value="168">1 week</option>
											</select>
										</div>
									{/if}
									<button name="event" value="dismiss" class="btn preset-tonal min-h-10 text-sm" aria-label={contextualActionLabel('Dismiss',item.title)}>Dismiss</button>
									{#if snoozed}
										<button name="event" value="reopen" class="btn preset-tonal-primary min-h-10 text-sm" aria-label={contextualActionLabel('Reopen',item.title)}>Reopen</button>
									{/if}
									<div class="flex gap-1 sm:ml-auto">
										{#each ['Helpful','Irrelevant'] as rating}
											<button class="btn min-h-10 px-2 text-sm text-surface-300 hover:preset-tonal" name="event" value={rating.toLowerCase()} aria-label={contextualActionLabel(rating,item.title)}>{rating}</button>
										{/each}
									</div>
								</form>
							{:else}
								<form method="POST" use:enhance={enhancePersonalForm} aria-label={contextualActionLabel('Review update',item.title)} class="flex flex-wrap items-center gap-2">
									<input type="hidden" name="intent" value="outcomeMark" />
									<input type="hidden" name="id" value={item.id} />
									<input type="hidden" name="revision" value={item.revision} />
									<button name="event" value="reopen" class="btn preset-tonal-primary min-h-10 text-sm" aria-label={contextualActionLabel('Reopen',item.title)}>Reopen</button>
								</form>
							{/if}
						</article>
					{:else}
						<p class="p-5 text-sm text-surface-300">{data.section === 'all' ? 'No updates to show.' : 'No open updates need review.'}</p>
					{/each}
				</div>
			{/if}
		</section>
		{#if detail && data.page}
			{@const item = data.page.items[0]}
			<section aria-labelledby="signals-heading">
				<div class="flex flex-wrap items-center justify-between gap-x-4">
					<h2 id="signals-heading" class="text-lg font-semibold">Update history</h2>
					<form method="POST" use:enhance={enhancePersonalForm}>
						<input type="hidden" name="intent" value="outcomeMark" />
						<input type="hidden" name="id" value={item.id} />
						<input type="hidden" name="revision" value={item.revision} />
						<button class={link} name="event" value="missed" aria-label={contextualActionLabel('Report as missed',item.title)}>Report as missed</button>
					</form>
				</div>
				<ol class="mt-3 divide-y divide-surface-800 text-sm text-surface-300">
					{#each data.history ?? [] as signal}
						<li class="flex flex-wrap items-center justify-between gap-2 py-3">
							<span><span class="font-medium text-surface-100 capitalize">{signal.event}</span> · {signal.actor}</span>
							<span class="tabular-nums">{timestamp(signal.at)}</span>
						</li>
					{:else}
						<li>{data.history ? 'No actions recorded yet.' : 'History is unavailable.'}</li>
					{/each}
				</ol>
			</section>
		{/if}
	{/if}
</div>
