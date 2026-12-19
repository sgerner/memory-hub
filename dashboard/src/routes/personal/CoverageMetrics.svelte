<script lang="ts">
	import { timestamp, type Coverage } from './outcomes';

	let { feed }: { feed: Coverage } = $props();
	const metrics = $derived(feed.metrics ?? {});
	const routine = $derived(feed.feed === 'routines');
	const accounting = $derived(feed.feed === 'accounting');
	const deliveries = $derived(feed.feed === 'learning' && metrics.batches_delivered != null);
	const extra = $derived(Object.entries(metrics).filter(([name]) =>
		!(deliveries && /^batches_(delivered|failed|suppressed)$/.test(name)) &&
		!(routine && /^days[123]_/.test(name)) &&
		!(accounting && ['linked', 'confirmed', 'observed', 'observed_only', 'as_of'].includes(name))));
	const comparisons = $derived(routine ? [1,3].filter(n => metrics['days' + n + '_predicted'] != null) : []);

	function metricValue(name: string, count: number) {
		if (name.endsWith('age_minutes')) {
			if (count < 60) return count + ' min';
			const hours = Math.floor(count / 60);
			return hours < 24 ? hours + ' h ' + (count % 60) + ' min' : Math.floor(hours / 24) + ' d ' + (hours % 24) + ' h';
		}
		return /(?:^|_)(?:as_of|checked_at|updated_at|last_success|last_checked|timestamp|epoch)$/.test(name)
			? timestamp(count) : count.toLocaleString('en-US');
	}
</script>

{#snippet replay(days: number)}
	{@const prefix = 'days' + days + '_'}
	{@const hits = metrics[prefix + 'hits']}
	{@const predicted = metrics[prefix + 'predicted']}
	{@const forwarded = metrics[prefix + 'forwarded']}
	{@const misses = metrics[prefix + 'misses']}
	{@const grace = metrics[prefix + 'grace']}
	<div class="space-y-1 border-l-2 border-surface-700 pl-3 leading-6 tabular-nums">
		<p class="font-medium text-surface-100">30-day replay · {days} prior {days === 1 ? 'day' : 'days'}
			{#if metrics[prefix + 'originals'] != null}<span class="font-normal text-surface-300"> · {metrics[prefix + 'originals']} originals</span>{/if}
		</p>
		{#if predicted == null || forwarded == null || hits == null || misses == null}
			<p>Replay counts are unavailable.</p>
		{:else}
			<p>
				{predicted ? hits + ' of ' + predicted + (predicted === 1 ? ' prediction' : ' predictions') + ' matched a forward.' : 'No predictions.'}
				{forwarded ? 'Missed ' + misses + ' of ' + forwarded + (forwarded === 1 ? ' observed forward.' : ' observed forwards.') : 'No observed forwards.'}
			</p>
			{#if predicted}
				<p class="text-sm text-surface-300">
					Unknown · {metrics[prefix + 'unknowns'] ?? '—'} &nbsp; Unconfirmed · {metrics[prefix + 'unconfirmed'] ?? '—'}
					{#if grace != null}&nbsp; In grace · {grace}{/if}
				</p>
			{/if}
		{/if}
	</div>
{/snippet}

{#if accounting}
	{@const linked = metrics.linked}
	{@const confirmed = metrics.confirmed}
	{@const observed = metrics.observed_only ?? metrics.observed}
	<div class="mt-3 space-y-1 border-l-2 border-surface-700 pl-3 leading-6 tabular-nums">
		<p class="font-medium text-surface-100">Farin intake · last 30 days</p>
		{#if linked == null}
			<p>Forward counts are unavailable.</p>
		{:else if linked === 0}
			<p>No linked forwards to verify.</p>
		{:else if confirmed == null || ['offline','unconfigured'].includes(feed.state)}
			<p>{linked} linked {linked === 1 ? 'forward' : 'forwards'}. Intake is unknown.</p>
		{:else}
			<p>Intake confirmed for {confirmed} of {linked} linked {linked === 1 ? 'forward' : 'forwards'}.</p>
			<p>Sent copy only · {observed ?? (confirmed + (metrics.failed ?? 0) + (metrics.missing ?? 0) === linked ? 0 : 'Unknown')}</p>
			<p>Confirmation includes pending intake. A sent copy alone leaves intake unknown.</p>
		{/if}
		{#if metrics.as_of}<p>Intake snapshot · {timestamp(metrics.as_of)}</p>{/if}
	</div>
{:else if routine}
	<div class="mt-3">{@render replay(2)}</div>
{:else if deliveries}
	<div class="mt-3 space-y-1 border-l-2 border-surface-700 pl-3 leading-6 tabular-nums">
		<p class="font-medium text-surface-100">Delivery batches · last 7 days</p>
		<p>{metrics.batches_delivered} delivered · {metrics.batches_failed ?? '—'} failed · {metrics.batches_suppressed ?? '—'} suppressed</p>
	</div>
{/if}

{#if extra.length || comparisons.length}
	<details class="mt-1">
		<summary class="cursor-pointer py-2 text-primary-300 focus-visible:outline-2 focus-visible:outline-primary-400">Metrics for {feed.feed}</summary>
		{#if comparisons.length}
			<div class="space-y-3 py-2">
				<p>Unknown means coverage is incomplete. Unconfirmed means no matching forward was found after the grace period.</p>
				{#each comparisons as days}{@render replay(days)}{/each}
			</div>
		{/if}
		{#if extra.length}
			<dl class="grid grid-cols-2 gap-3 py-2 sm:grid-cols-3">
				{#each extra as [name,count]}
					<div><dt class="first-letter:uppercase">{name.replace(/_age_minutes$/, '_age').replaceAll('_',' ')}</dt><dd class="text-base font-medium text-surface-100 tabular-nums">{metricValue(name,count)}</dd></div>
				{/each}
			</dl>
		{/if}
	</details>
{/if}
