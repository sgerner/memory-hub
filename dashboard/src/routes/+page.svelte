<script lang="ts">
	import { enhance } from '$app/forms';
	import { goto } from '$app/navigation';
	import { fade, fly } from 'svelte/transition';
	import { formatMemoryDate, formatProvenance, parseMemoryDate } from '$lib/provenance';
	import { memoryHref } from '$lib/memory-reader';
	import {
		formatRecallDiagnostics,
		formatScoreBreakdown,
		resolveRowScore
	} from '$lib/recall-explain';

	let { data, form } = $props();

	let pendingAction = $state<string | null>(null);
	let expandedBreakdowns = $state<Record<string, boolean>>({});
	const loadingRows = [0, 1, 2];

	const recallDiagnostics = $derived(formatRecallDiagnostics(form?.recallExplanation));

	const breakdownKey = (memory: { category: string; id: string }) => `${memory.category}:${memory.id}`;

	const toggleBreakdown = (key: string) => {
		expandedBreakdowns = {
			...expandedBreakdowns,
			[key]: !expandedBreakdowns[key]
		};
	};

	const makeEnhancer = (action: string) => {
		return () => {
			pendingAction = action;
			if (action === 'recall') {
				expandedBreakdowns = {};
			}
			return async ({ update }: { update: () => Promise<void> }) => {
				try { await update(); } finally { pendingAction = null; }
			};
		};
	};

	const lifecycle = (memory: { metadata?: Record<string, unknown> }) =>
		String(memory.metadata?.lifecycle_status ?? 'active');

	const dateLabel = (memory: { metadata?: Record<string, unknown> }) => formatMemoryDate(memory);

	const formatAuditDate = (value: unknown) => {
		const date = parseMemoryDate(value);
		return date
			? date.toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric', timeZone: 'UTC' })
			: null;
	};

	const formatAudit = (label: string, timestamp: unknown, reason: unknown) => {
		const date = formatAuditDate(timestamp);
		const text = typeof reason === 'string' ? reason.trim() : '';
		if (!date && !text) return null;
		const head = date ? `${label} ${date}` : label;
		return text ? `${head} · ${text}` : head;
	};

	const auditSummary = (memory: { metadata?: Record<string, unknown> }) => {
		const meta = memory.metadata ?? {};
		const status = lifecycle(memory);
		if (status === 'archived') {
			return formatAudit('Archived', meta.archived_at, meta.archive_reason);
		}
		if (status === 'forgotten') {
			return formatAudit('Forgotten', meta.forgotten_at, meta.forget_reason);
		}
		if (status === 'active') {
			return formatAudit('Restored', meta.restored_at, meta.restore_reason);
		}
		return (
			formatAudit('Archived', meta.archived_at, meta.archive_reason) ??
			formatAudit('Forgotten', meta.forgotten_at, meta.forget_reason) ??
			formatAudit('Restored', meta.restored_at, meta.restore_reason)
		);
	};

	const actionBusy = (...actions: string[]) => actions.includes(pendingAction ?? '');

	const runtimeDotClass = (status: string) => {
		if (status === 'running' || status === 'healthy' || status === 'ok' || status === 'busy') return 'running';
		if (status === 'error') return 'error';
		if (status === 'deferred' || status === 'queued' || status === 'degraded') return 'warn';
		return 'idle';
	};

	const runtimeReason = (entry: { data?: Record<string, unknown> | null }) => {
		const rawStatus = String(entry.data?.status ?? 'unknown');
		if (['idle','running','healthy','ok','busy'].includes(rawStatus)) return '';
		if (entry.data?.last_error) return String(entry.data.last_error).slice(0, 60);
		if (rawStatus === 'deferred' || rawStatus === 'queued') return 'Waiting for next cycle';
		if (rawStatus === 'degraded') return 'Running degraded';
		if (rawStatus === 'stalled') return 'Stalled – needs attention';
		return '';
	};

	// Active view: 'query' | 'store' | 'records'
	let activeView = $state<'query' | 'store'>('query');

	const statusPillClass = (status: string) =>
		status === 'active' ? 'active' : status === 'forgotten' ? 'forgotten' : 'archived';
</script>

<svelte:head>
	<title>Memory Hub</title>
</svelte:head>

<main id="main-content" tabindex="-1" class="shell pb-24 pt-8 md:pt-12 scroll-mt-24 outline-none">
	<h1 class="sr-only">Memory Hub Overview</h1>

	<!-- Flash messages -->
	{#if data.backendError}
		<div class="font-mono text-xs text-error-400 border border-error-400/20 bg-error-900/20 px-4 py-3 mb-8" transition:fade>
			<span class="opacity-50 mr-2">!</span>{data.backendError}
		</div>
	{/if}
	{#if form?.message}
		<div class="font-mono text-xs text-primary-300 border border-primary-400/20 bg-primary-900/10 px-4 py-3 mb-8" transition:fade>
			<span class="opacity-50 mr-2">→</span>{form.message}
		</div>
	{/if}

	<!-- ══════════════════════════════════════════════════════════════════════
	     COMMAND INTERFACE
	     ══════════════════════════════════════════════════════════════════ -->
	<div class="max-w-3xl mx-auto mb-16 md:mb-20">

		<!-- Mode toggle -->
		<div class="flex items-center gap-6 mb-8">
			<button
				type="button"
				aria-pressed={activeView === 'query'}
				onclick={() => { activeView = 'query'; }}
				class="font-mono text-[0.65rem] font-bold tracking-[0.2em] uppercase pb-2 border-b-2 transition-all focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-300 {activeView === 'query' ? 'text-primary-300 border-primary-400' : 'text-subtle border-transparent hover:text-muted'}"
			>
				Query
			</button>
			<button
				type="button"
				aria-pressed={activeView === 'store'}
				onclick={() => { activeView = 'store'; }}
				class="font-mono text-[0.65rem] font-bold tracking-[0.2em] uppercase pb-2 border-b-2 transition-all focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-300 {activeView === 'store' ? 'text-primary-300 border-primary-400' : 'text-subtle border-transparent hover:text-muted'}"
			>
				Record
			</button>
		</div>

		<!-- ── QUERY FORM ── -->
		{#if activeView === 'query'}
			<form
				method="POST"
				action="?/recall"
				use:enhance={makeEnhancer('recall')}
				aria-busy={actionBusy('recall')}
				transition:fade={{ duration: 120 }}
			>
				<div class="command-prompt">
					<div class="command-input-wrap">
						<span class="command-cursor">›</span>
						<label class="sr-only" for="query-input">Search query</label>
						<textarea
							id="query-input"
							class="command-textarea min-h-[3.5rem] max-h-48"
							name="query"
							rows="2"
							placeholder="What decisions did I make about authentication last month?"
							required
						>{form?.operation === 'recall' ? form.query : ''}</textarea>
					</div>
				</div>

				<div class="flex flex-wrap items-center justify-between gap-4 mt-5">
					<div class="flex-1 min-w-36 max-w-xs">
						<label class="sr-only" for="query-category">Category</label>
						<select
							id="query-category"
							class="field-select"
							name="category"
							value={form?.operation === 'recall' ? (form.category ?? '') : ''}
						>
							<option value="">All categories</option>
							{#each data.categories as cat}
								<option value={cat}>{cat}</option>
							{/each}
						</select>
					</div>
					<label class="inline-flex items-center gap-2.5 cursor-pointer select-none font-mono text-xs text-surface-300">
						<input
							id="query-explain"
							type="checkbox"
							name="explain"
							value="true"
							class="hub-checkbox"
							checked={form?.operation === 'recall' ? Boolean(form.explain) : false}
						/>
						<span>Explain ranking</span>
					</label>
					<button class="btn-primary" type="submit" disabled={actionBusy('recall')}>
						{#if actionBusy('recall')}
							<span class="pulse-dot mr-2"></span>searching
						{:else}
							search memory
						{/if}
					</button>
				</div>
			</form>

		<!-- ── STORE FORM ── -->
		{:else}
			<form
				method="POST"
				action="?/store"
				use:enhance={makeEnhancer('store')}
				aria-busy={actionBusy('store')}
				transition:fade={{ duration: 120 }}
			>
				<div class="command-prompt">
					<div class="command-input-wrap" style="border-color: color-mix(in srgb, var(--color-secondary-500) 60%, transparent)">
						<span class="command-cursor" style="color: var(--color-secondary-400)">+</span>
						<label class="sr-only" for="record-content">Memory content</label>
						<textarea
							id="record-content"
							class="command-textarea min-h-[3.5rem] max-h-48"
							name="content"
							rows="2"
							placeholder="Prefer Authentik forward auth for all dashboard routes."
							required
						></textarea>
					</div>
				</div>

				<div class="flex flex-wrap items-center gap-4 mt-5">
					<div class="min-w-36">
						<label class="sr-only" for="record-kind">Memory kind</label>
						<select id="record-kind" class="field-select" name="kind">
							{#each ['fact', 'preference', 'decision', 'procedure', 'observation', 'episode'] as k}
								<option value={k}>{k}</option>
							{/each}
						</select>
					</div>
					<div class="min-w-32">
						<label class="sr-only" for="record-retention">Retention</label>
						<select id="record-retention" class="field-select" name="retention">
							<option value="normal">normal</option>
							<option value="durable">durable</option>
							<option value="ephemeral">ephemeral</option>
						</select>
					</div>
					<button class="btn-primary" style="background: var(--color-secondary-500)" type="submit" disabled={actionBusy('store')}>
						{#if actionBusy('store')}
							<span class="pulse-dot mr-2"></span>storing
						{:else}
							commit fact
						{/if}
					</button>
				</div>
				<input type="hidden" name="category" value="agent" />
				<input type="hidden" name="importance" value="0.5" />
				<input type="hidden" name="confidence" value="0.8" />
			</form>
		{/if}
	</div>

	<!-- ══════════════════════════════════════════════════════════════════════
	     RECALL RESULTS  (only shown when present)
	     ══════════════════════════════════════════════════════════════════ -->
	{#if form?.recallResults || (actionBusy('recall') && !form?.recallResults)}
		<section class="mb-16" aria-labelledby="recall-results-heading" transition:fly={{ y: 16, duration: 240 }}>
			<div class="flex flex-wrap items-center justify-between gap-3 mb-6">
				<div class="flex items-center gap-3">
					<h2 id="recall-results-heading" class="section-label">Results</h2>
					{#if form?.recallResults}
						<span class="font-mono text-[0.6rem] text-muted">
							{form.recallResults.length} match{form.recallResults.length === 1 ? '' : 'es'}
						</span>
					{/if}
				</div>
				{#if recallDiagnostics}
					<div class="flex flex-wrap items-center gap-2.5 font-mono text-[0.68rem] text-muted" data-testid="recall-diagnostics">
						<span>{recallDiagnostics.summary}</span>
						{#each recallDiagnostics.warnings as warning}
							<span class="explain-badge warn">{warning}</span>
						{/each}
					</div>
				{/if}
				{#if form?.recallResults}
					<a href="/" class="ghost-btn">dismiss</a>
				{/if}
			</div>

			{#if actionBusy('recall') && !form?.recallResults}
				<div class="space-y-px">
					{#each loadingRows as _}
						<div class="shimmer h-20"></div>
					{/each}
				</div>
			{:else if form?.recallResults}
				{#if form.recallResults.length === 0}
					<p class="font-mono text-sm text-subtle py-8">No matches found.</p>
				{:else}
					<div>
						{#each form.recallResults as memory (memory.id)}
							{@const provenance = formatProvenance(memory)}
							{@const date = dateLabel(memory)}
							{@const scoreSummary = resolveRowScore(memory)}
							{@const rowKey = breakdownKey(memory)}
							{@const breakdownOpen = Boolean(expandedBreakdowns[rowKey])}
							<div class="memory-row" transition:fly={{ y: 8, duration: 160 }}>
								<div class="flex flex-wrap items-center justify-between gap-2 mb-1.5">
									<div class="flex flex-wrap items-baseline gap-x-3 gap-y-1">
										<span class="status-pill {statusPillClass(lifecycle(memory))}">
											{lifecycle(memory)}
										</span>
										<span class="font-mono text-[0.65rem] text-surface-300 font-medium">{memory.category}</span>
										<span class="font-mono text-[0.58rem] text-surface-500 tracking-wider">
											#{String(memory.id).slice(0, 12)}
										</span>
										{#if date}
											<span class="font-mono text-[0.58rem] text-surface-500">
												{date}
											</span>
										{/if}
									</div>
									<div class="flex items-center gap-2.5 shrink-0">
										{#if scoreSummary.badge}
											<span class="explain-badge {scoreSummary.badgeTone === 'hybrid' ? 'hybrid' : ''}">
												{scoreSummary.badge}
											</span>
										{/if}
										<span class="font-mono text-[0.62rem] text-surface-300 tabular-nums">
											{scoreSummary.label}
										</span>
										{#if scoreSummary.barWidth !== null}
											<div class="w-16 h-1 bg-white/10 overflow-hidden">
												<div
													class="h-full {scoreSummary.barTone === 'primary' ? 'bg-primary-500' : 'bg-surface-400'}"
													style="width: {scoreSummary.barWidth}%"
												></div>
											</div>
										{/if}
									</div>
								</div>
								{#if provenance}
									<p class="memory-provenance" title={provenance}>{provenance}</p>
								{/if}
								<a
									class="memory-body memory-source-link text-surface-200"
									href={memoryHref(memory.category, memory.id)}
									aria-label={`Read source: ${String(memory.document).replace(/\s+/g, ' ').trim().slice(0, 120)}`}
								>{memory.document}</a>
								{#if memory.explanation}
									{@const breakdownId = `breakdown-${memory.category}-${memory.id}`}
									<div>
										<button
											type="button"
											class="explain-toggle"
											aria-expanded={breakdownOpen}
											aria-controls={breakdownId}
											onclick={() => toggleBreakdown(rowKey)}
										>
											<span aria-hidden="true">{breakdownOpen ? '▾' : '▸'}</span>
											<span>Score breakdown</span>
										</button>
										{#if breakdownOpen}
											<div id={breakdownId} class="explain-breakdown">
												{#each formatScoreBreakdown(memory.explanation) as metric}
													<div class="flex flex-col gap-0.5">
														<span class="text-[0.6rem] uppercase tracking-[0.08em] text-subtle">
															{metric.label}
														</span>
														<span class="text-xs {metric.highlight ? 'text-primary-300 font-semibold' : 'text-surface-200'}">
															{metric.value}
														</span>
													</div>
												{/each}
											</div>
										{/if}
									</div>
								{/if}
							</div>
						{/each}
					</div>
				{/if}
			{/if}
		</section>
	{/if}

	<!-- ══════════════════════════════════════════════════════════════════════
	     RECORDS DATABASE
	     ══════════════════════════════════════════════════════════════════ -->
	<section id="records" aria-labelledby="records-heading">
		<h2 id="records-heading" class="sr-only">Memory Records</h2>
		<!-- Category tabs -->
		<div class="flex flex-wrap items-center justify-between gap-4 mb-6">
			<nav aria-label="Memory categories" class="cat-tabs overflow-x-auto no-scrollbar">
				{#each data.categories as cat}
					<a
						class="cat-tab {data.category === cat ? 'active' : ''}"
						href={`/?category=${cat}&inactive=${data.includeInactive}#records`}
						aria-current={data.category === cat ? 'true' : undefined}
					>
						{cat}
					</a>
				{/each}
			</nav>
			<button
				type="button"
				class="ghost-btn {data.includeInactive ? 'warn' : ''}"
				aria-pressed={data.includeInactive}
				onclick={() => goto(`/?category=${data.category}&inactive=${!data.includeInactive}#records`)}
			>
				{data.includeInactive ? '× inactive' : '+ inactive'}
			</button>
		</div>

		<!-- Records -->
		{#if pendingAction && !['recall','store'].includes(pendingAction)}
			<div class="shimmer h-14 mb-2"></div>
		{/if}

		{#if data.memories.length === 0}
			<p class="font-mono text-xs text-subtle py-16 text-center">
				No records in <em class="not-italic text-muted">{data.category}</em>
				{#if !data.includeInactive} — try enabling inactive{/if}
			</p>
		{:else}
			<div>
				{#each data.memories as memory (memory.id)}
					{@const provenance = formatProvenance(memory)}
					{@const date = dateLabel(memory)}
					<div class="memory-row" transition:fly={{ y: 8, duration: 160 }}>
						<div class="flex flex-col sm:flex-row sm:items-start sm:justify-between gap-3">
							<!-- Left: meta + content -->
							<div class="min-w-0 flex-1">
								<div class="flex flex-wrap items-baseline gap-x-3 gap-y-1 mb-1.5">
									<span class="status-pill {statusPillClass(lifecycle(memory))}">
										{lifecycle(memory)}
									</span>
									<span class="font-mono text-[0.58rem] text-surface-500 tracking-wider">
										#{String(memory.id).slice(0, 12)}
									</span>
									{#if date}
										<span class="font-mono text-[0.58rem] text-surface-500">
											{date}
										</span>
									{/if}
								</div>
								{#if provenance}
									<p class="memory-provenance" title={provenance}>{provenance}</p>
								{/if}
								<a
									class="memory-body memory-source-link text-surface-200"
									href={memoryHref(memory.category, memory.id)}
									aria-label={`Read source: ${String(memory.document).replace(/\s+/g, ' ').trim().slice(0, 120)}`}
								>{memory.document}</a>
								{#if auditSummary(memory)}
									<p class="font-mono text-[0.65rem] text-surface-500 mt-1.5">
										{auditSummary(memory)}
									</p>
								{/if}
							</div>

							<!-- Right: actions -->
							<div class="flex items-center gap-2 shrink-0 sm:pl-4">
								{#if lifecycle(memory) === 'active'}
									<form method="POST" action="?/archive" use:enhance={makeEnhancer(`archive-${memory.id}`)}>
										<input type="hidden" name="category" value={memory.category} />
										<input type="hidden" name="id" value={memory.id} />
										<button class="ghost-btn warn" type="submit" disabled={actionBusy(`archive-${memory.id}`)}>
											{actionBusy(`archive-${memory.id}`) ? '…' : 'archive'}
										</button>
									</form>
									<form method="POST" action="?/forget" use:enhance={makeEnhancer(`forget-${memory.id}`)}>
										<input type="hidden" name="category" value={memory.category} />
										<input type="hidden" name="id" value={memory.id} />
										<button class="ghost-btn danger" type="submit" disabled={actionBusy(`forget-${memory.id}`)}>
											{actionBusy(`forget-${memory.id}`) ? '…' : 'forget'}
										</button>
									</form>
								{:else}
									<form method="POST" action="?/restore" use:enhance={makeEnhancer(`restore-${memory.id}`)}>
										<input type="hidden" name="category" value={memory.category} />
										<input type="hidden" name="id" value={memory.id} />
										<button class="ghost-btn restore" type="submit" disabled={actionBusy(`restore-${memory.id}`)}>
											{actionBusy(`restore-${memory.id}`) ? '…' : 'restore'}
										</button>
									</form>
								{/if}
							</div>
						</div>
					</div>
				{/each}
			</div>
		{/if}
	</section>

</main>
