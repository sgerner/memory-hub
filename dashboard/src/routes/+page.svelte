<script lang="ts">
	import { enhance } from '$app/forms';
	import { goto, invalidate } from '$app/navigation';
	import { navigating } from '$app/state';
	import Icon from '$lib/Icon.svelte';
	import { onMount, tick, untrack } from 'svelte';
	import { SvelteMap, SvelteSet } from 'svelte/reactivity';
	import { prefersReducedMotion } from 'svelte/motion';
	import { fade, fly } from 'svelte/transition';
	import { contextualActionLabel } from '$lib/a11y-links';
	import { writeCategory } from '$lib/categories';
	import {
		LIFECYCLE_STATUS_VALUES,
		MAX_PROJECT_FILTER_CHARS,
		buildRecordsHref,
		formatRecordsEmptyMessage,
		parseLifecycleStatus,
		recordsLifecycleSelectValue,
		type RecordsLifecycleSelectValue
	} from '$lib/memory-filters';
	import { formatMemoryDate, formatProvenance, parseMemoryDate } from '$lib/provenance';
	import { memoryHref, memoryLifecycleStatus, isSupersededMemory, supersessionTarget } from '$lib/memory-reader';
	import {
		formatRecallDegradation,
		formatRecallDiagnostics,
		formatScoreBreakdown,
		getInactiveDropHintCount,
		resolveRowScore
	} from '$lib/recall-explain';
	import { formatFocusShortcut, isMemoryFocusShortcut } from '$lib/shortcuts';

	let { data, form } = $props();

	let pendingRecall = $state(false);
	let pendingStore = $state(false);
	let pendingItems = new SvelteSet<string>();
	let optimisticHidden = new SvelteSet<string>();
	let optimisticLifecycle = new SvelteMap<string, string>();
	let expandedBreakdowns = $state<Record<string, boolean>>({});
	let recordsHeadingEl = $state<HTMLHeadingElement | undefined>();
	let memoryRowLinkEls = $state<Record<string, HTMLAnchorElement | undefined>>({});
	let memoryActionSummaryEls = $state<Record<string, HTMLElement | undefined>>({});
	const loadingRows = [0, 1, 2];

	const isNavigatingRecords = $derived(navigating.to?.url.pathname === '/');
	const itemKeyOf = (category: string, id: string | number) => `${category}:${id}`;
	const displayedMemories = $derived(
		data.memories.filter((memory) => !optimisticHidden.has(itemKeyOf(memory.category, memory.id)))
	);

	const recallDegradation = $derived(
		form?.operation === 'recall' ? formatRecallDegradation(form) : null
	);
	const recallDiagnostics = $derived(formatRecallDiagnostics(form?.recallExplanation));
	const inactiveDropHintCount = $derived(
		getInactiveDropHintCount(
			form?.recallExplanation,
			form?.operation === 'recall' ? Boolean(form.includeInactive) : false
		)
	);
	const hasHomeFormError = $derived(Boolean(form && 'error' in form && form.error && form.message));
	const recallQueryError = $derived(
		hasHomeFormError &&
			form?.operation === 'recall' &&
			!('query' in form && typeof form.query === 'string' && form.query.trim())
	);
	const recallProjectError = $derived(
		hasHomeFormError &&
			form?.operation === 'recall' &&
			!recallQueryError &&
			'project' in form &&
			typeof form.project === 'string' &&
			form.project.trim().length > MAX_PROJECT_FILTER_CHARS
	);
	const storeProjectError = $derived(
		hasHomeFormError &&
			form?.operation === 'store' &&
			'project' in form &&
			typeof form.project === 'string' &&
			form.project.trim().length > MAX_PROJECT_FILTER_CHARS &&
			form.message !== 'Memory content is required.'
	);
	const storeContentError = $derived(
		hasHomeFormError && form?.operation === 'store' && 'project' in form && !storeProjectError
	);

	const toggleBreakdown = (key: string) => {
		expandedBreakdowns = { ...expandedBreakdowns, [key]: !expandedBreakdowns[key] };
	};

	function closeMenu(target?: Node) {
		const menu = document.querySelector<HTMLDetailsElement>('details[name="actions"][open]');
		if (!menu || (target && menu.contains(target))) return;
		menu.open = false;
		if (!target) menu.querySelector('summary')?.focus();
	}

	const makeEnhancer = (action: string, options?: { invalidate?: string | false }) => {
		return ({
			formElement,
			submitter
		}: {
			formElement: HTMLFormElement;
			submitter: HTMLElement | null;
		}) => {
			const categoryControl = formElement.elements.namedItem('category');
			const memoryCategory = categoryControl instanceof HTMLInputElement ? categoryControl.value : '';
			const idControl = formElement.elements.namedItem('id');
			const memoryId = idControl instanceof HTMLInputElement ? idControl.value : '';
			const isItemAction = Boolean(memoryId && memoryCategory && (action === 'archive' || action === 'forget' || action === 'restore'));
			const rowKey = isItemAction ? itemKeyOf(memoryCategory, memoryId) : '';
			const rowIndex = memoryId
				? displayedMemories.findIndex((memory) => String(memory.id) === memoryId)
				: -1;

			if (action === 'recall') {
				pendingRecall = true;
				expandedBreakdowns = {};
			} else if (action === 'store') {
				pendingStore = true;
			} else if (rowKey) {
				pendingItems.add(rowKey);
				if (action === 'archive' || action === 'forget') {
					if (!data.includeInactive && (!data.lifecycleStatus || data.lifecycleStatus === 'active')) {
						optimisticHidden.add(rowKey);
					} else {
						optimisticLifecycle.set(rowKey, action === 'archive' ? 'archived' : 'forgotten');
					}
				} else if (action === 'restore') {
					optimisticLifecycle.set(rowKey, 'active');
				}
			}
			closeMenu();
			return async ({
				result,
				update
			}: {
				result: { type: string };
				update: (options?: { reset?: boolean; invalidateAll?: boolean }) => Promise<void>;
			}) => {
				try {
					// A failed store keeps the typed values; everything else resets as usual.
					await update({ invalidateAll: false, reset: action !== 'store' || result.type === 'success' });
					if (action === 'recall') {
						const returnedProject =
							form?.operation === 'recall' && typeof form.project === 'string'
								? form.project
								: searchProject.trim();
						searchProject = returnedProject;
						if (projectInput) projectInput.value = returnedProject;
					} else if (action === 'store' && result.type === 'success') {
						await tick();
						recordProject = data.project;
					}
					const target = options?.invalidate === undefined ? 'app:memories' : options.invalidate;
					if (target && result.type === 'success') {
						await invalidate(target);
					}
				} finally {
					if (action === 'recall') {
						pendingRecall = false;
					} else if (action === 'store') {
						pendingStore = false;
					} else if (rowKey) {
						pendingItems.delete(rowKey);
						optimisticHidden.delete(rowKey);
						optimisticLifecycle.delete(rowKey);
					}
				}
				await tick();
				if (document.activeElement !== document.body) return;
				if (memoryId) {
					const survived = displayedMemories.some((memory) => String(memory.id) === memoryId);
					if (survived) {
						const summaryEl = memoryActionSummaryEls[memoryId];
						const linkEl = memoryRowLinkEls[memoryId];
						if (summaryEl?.isConnected) {
							summaryEl.focus();
						} else if (linkEl?.isConnected) {
							linkEl.focus();
						} else if (recordsHeadingEl?.isConnected) {
							recordsHeadingEl.focus();
						}
						return;
					}
					const remaining = displayedMemories;
					const targetIndex = rowIndex >= 0 ? Math.min(rowIndex, remaining.length - 1) : 0;
					const nextMemory = remaining[targetIndex];
					const nextId = nextMemory ? String(nextMemory.id) : '';
					const nextLink = nextId ? memoryRowLinkEls[nextId] : undefined;
					const nextSummary = nextId ? memoryActionSummaryEls[nextId] : undefined;
					if (nextLink?.isConnected) {
						nextLink.focus();
					} else if (nextSummary?.isConnected) {
						nextSummary.focus();
					} else if (recordsHeadingEl?.isConnected) {
						recordsHeadingEl.focus();
					}
					return;
				}
				if (submitter instanceof HTMLElement && submitter.isConnected) {
					submitter.focus();
				} else if (action === 'store' && recordInput?.isConnected) {
					recordInput.focus();
				} else if (action === 'recall' && queryInput?.isConnected) {
					queryInput.focus();
				}
			};
		};
	};

	const lifecycle = (memory: {
		category?: string;
		id?: string | number;
		lifecycle_status?: unknown;
		metadata?: Record<string, unknown>;
	}) => {
		if (memory.category && memory.id !== undefined) {
			const override = optimisticLifecycle.get(itemKeyOf(memory.category, memory.id));
			if (override) return override;
		}
		return memoryLifecycleStatus(memory);
	};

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

	const actionBusy = (action: string) =>
		action === 'recall' ? pendingRecall : action === 'store' ? pendingStore : pendingItems.has(action);

	const duration = $derived(prefersReducedMotion.current ? 0 : 180);
	const canRecord = $derived(Boolean(writeCategory(data.categories)));
	let recording = $state(untrack(() => form?.operation === 'store'));
	let draft = $state("");
	let kind = $state("fact");
	let retention = $state("normal");
	let recordProject = $state(
		untrack(() => (form?.operation === 'store' && typeof form.project === 'string' ? form.project : data.project))
	);
	let searchCategory = $state(untrack(() => (form?.operation === 'recall' ? (form.category ?? '') : "")));
	let searchProject = $state(
		untrack(() => (form?.operation === 'recall' && typeof form.project === 'string' ? form.project : ''))
	);
	let recordsProject = $state(untrack(() => data.project));
	let queryInput = $state<HTMLTextAreaElement>();
	let projectInput = $state<HTMLInputElement>();
	let recordsProjectInput = $state<HTMLInputElement>();
	let recordInput = $state<HTMLTextAreaElement>();

	$effect(() => {
		recordsProject = data.project;
	});

	// Derived so that reloads with an unchanged project filter don't overwrite what was typed.
	const filterProject = $derived(data.project);
	$effect(() => {
		recordProject = filterProject;
	});

	$effect(() => {
		if (form?.operation === 'recall' && typeof form.project === 'string') {
			searchProject = form.project;
		}
	});

	const selectedLifecycleValue = $derived<RecordsLifecycleSelectValue>(
		recordsLifecycleSelectValue(data.lifecycleStatus, data.includeInactive)
	);
	const showInactiveChecked = $derived(
		data.includeInactive || (data.lifecycleStatus !== null && data.lifecycleStatus !== 'active')
	);

	function navigateRecords(options: {
		category?: string;
		includeInactive?: boolean;
		lifecycleStatus?: typeof data.lifecycleStatus;
		project?: string;
	}) {
		const href = buildRecordsHref({
			category: options.category ?? data.category,
			includeInactive: options.includeInactive ?? data.includeInactive,
			lifecycleStatus:
				options.lifecycleStatus !== undefined ? options.lifecycleStatus : data.lifecycleStatus,
			project: options.project !== undefined ? options.project : data.project
		});
		void goto(href, { noScroll: true, keepFocus: true });
	}

	function handleLifecycleChange(value: string) {
		if (value === '') {
			navigateRecords({ includeInactive: false, lifecycleStatus: null });
			return;
		}
		if (value === 'all') {
			navigateRecords({ includeInactive: true, lifecycleStatus: null });
			return;
		}
		const status = parseLifecycleStatus(value);
		navigateRecords({ includeInactive: false, lifecycleStatus: status });
	}

	function handleShowInactiveToggle() {
		navigateRecords({ includeInactive: !showInactiveChecked, lifecycleStatus: null });
	}

	function handleRecordsProjectSubmit(event: SubmitEvent) {
		event.preventDefault();
		navigateRecords({ project: recordsProject.trim() });
	}

	function clearRecordsProject() {
		recordsProject = '';
		if (recordsProjectInput?.isConnected) {
			recordsProjectInput.focus();
		} else if (recordsHeadingEl?.isConnected) {
			recordsHeadingEl.focus();
		}
		navigateRecords({ project: '' });
	}
	const categories: Record<string, { title: string; icon: 'agent' | 'mail' | 'note' | 'file' | 'code' }> = {
		agent: { title: 'Agent', icon: 'agent' },
		emails: { title: 'Email', icon: 'mail' },
		obsidian: { title: 'Obsidian', icon: 'note' },
		documents: { title: 'Documents', icon: 'file' },
		code: { title: 'Code', icon: 'code' }
	};
	const categoryInfo = (name: string) => categories[name] ?? { title: name, icon: 'file' as const };
	let shortcutLabel = $state<'⌘K' | 'Ctrl+K'>('Ctrl+K');
	onMount(() => {
		const nav = navigator as Navigator & { userAgentData?: { platform?: string } };
		shortcutLabel = formatFocusShortcut(nav.userAgentData?.platform || navigator.platform || navigator.userAgent);
	});
	function shortcut(event: KeyboardEvent) {
		if (!isMemoryFocusShortcut(event)) return;
		event.preventDefault();
		(recording ? recordInput : queryInput)?.focus();
	}
</script>

<svelte:head><title>Memory Hub</title></svelte:head>
<svelte:window onkeydown={(event) => {
	if (event.key === 'Escape') closeMenu();
	shortcut(event);
}} onclick={(event) => closeMenu(event.target as Node)} />

<main id="main-content" tabindex="-1" class="mx-auto w-full max-w-5xl min-w-0 outline-none">
	<header class="relative isolate flex min-h-28 flex-wrap items-center justify-between gap-4 py-4 sm:min-h-36">
		<div aria-hidden="true" class="pointer-events-none absolute inset-0 -z-10 overflow-hidden">
			<svg aria-hidden="true" viewBox="0 0 660 150" class="absolute right-0 h-full w-3/4 opacity-35 sm:opacity-80" preserveAspectRatio="none">
				<defs>
					<linearGradient id="wave">
						<stop stop-color="currentColor" stop-opacity="0"/>
						<stop offset=".32" class="text-secondary-300" stop-color="currentColor"/>
						<stop offset=".6" class="text-primary-400" stop-color="currentColor"/>
						<stop offset="1" class="text-tertiary-400" stop-color="currentColor" stop-opacity="0"/>
					</linearGradient>
				</defs>
				{#each Array(33) as _, i}
					<path fill="none" stroke="url(#wave)" stroke-width="1" d={`M0 ${100-i} C180 ${100-i*3.2} 184 ${-35+i*7} 308 ${64+i*1.7} S450 ${-48+i*6} 660 ${71+i*1.2}`}/>
				{/each}
			</svg>
		</div>
		<h1 class="text-3xl font-semibold tracking-tight sm:text-5xl">Memory</h1>
		{#if canRecord}
			<button class="btn min-h-11 preset-tonal-surface text-sm font-medium" onclick={() => recording = !recording}>
				<Icon name={recording ? 'search' : 'add'} size={18}/>{recording ? 'Search' : 'New memory'}
			</button>
		{/if}
	</header>
	{#if data.backendError}
		<p role="alert" class="card preset-tonal-error mb-5 p-4" transition:fade={{duration}}>{data.backendError}</p>
	{/if}
	{#if form?.message}
		<p role={hasHomeFormError ? 'alert' : 'status'} id={hasHomeFormError ? 'home-form-error' : undefined} class="card mb-5 p-4 {hasHomeFormError ? 'preset-tonal-error' : 'preset-tonal'}" transition:fade={{duration}}>{form.message}</p>
	{/if}

	{#if !recording}
		<form method="POST" action="?/recall" use:enhance={makeEnhancer('recall', { invalidate: false })} aria-busy={actionBusy('recall')}
			class="card preset-filled-surface-100-900 space-y-3 p-3 shadow-lg focus-within:ring-2 focus-within:ring-primary-400"
			in:fly={{ y: 6, duration }}>
			<div class="grid grid-cols-1 items-center gap-3 sm:grid-cols-[minmax(0,1fr)_auto]">
				<label class="flex min-w-0 items-center gap-3 px-2">
					<span class="text-surface-300"><Icon name="search" size={22}/></span>
					<span class="sr-only">Search query</span>
					<textarea bind:this={queryInput} id="query-input" class="field-sizing-content min-h-11 max-h-32 w-full resize-none bg-transparent py-2.5 outline-none placeholder:text-surface-300"
						name="query" rows="1" placeholder="Search your memories…" aria-keyshortcuts="Control+K Meta+K" required
						aria-invalid={recallQueryError ? 'true' : undefined}
						aria-describedby={recallQueryError ? 'home-form-error' : undefined}
						onkeydown={(e) => {
							if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
								e.preventDefault();
								if (!pendingRecall) e.currentTarget.form?.requestSubmit();
							}
						}}>{form?.operation === 'recall' ? form.query : ''}</textarea>
					<kbd aria-hidden="true" class="badge preset-tonal hidden shrink-0 whitespace-nowrap select-none xl:inline-flex">{shortcutLabel}</kbd>
				</label>
				<button class="btn preset-filled-primary-400-600 min-h-11 font-medium" type="submit" disabled={actionBusy('recall')}>
					{actionBusy('recall') ? 'Searching…' : 'Search'} <Icon name="arrow" size={17}/>
				</button>
			</div>
			<div class="flex flex-wrap items-center gap-3 border-t border-surface-800/70 pt-3">
				<div class="flex w-full min-w-0 flex-col gap-1 sm:w-auto sm:flex-row sm:items-center sm:gap-2">
					<label for="query-category" class="text-xs whitespace-nowrap text-surface-300">Category</label>
					<select bind:value={searchCategory} id="query-category" class="select min-h-11 w-full min-w-0 text-sm sm:w-auto" name="category">
						<option value="" selected={searchCategory === ''}>All categories</option>
						{#each data.categories as cat}<option value={cat} selected={searchCategory === cat}>{categoryInfo(cat).title}</option>{/each}
					</select>
				</div>
				<div class="flex w-full min-w-0 flex-col gap-1 sm:w-auto sm:flex-row sm:items-center sm:gap-2">
					<label for="query-project" class="text-xs whitespace-nowrap text-surface-300">Project</label>
					<input bind:this={projectInput} bind:value={searchProject} id="query-project" type="text" class="input min-h-11 w-full min-w-0 text-sm sm:w-48" name="project" maxlength={MAX_PROJECT_FILTER_CHARS} placeholder="Filter by project…" aria-invalid={recallProjectError ? 'true' : undefined} aria-describedby={recallProjectError ? 'home-form-error' : undefined}/>
				</div>
				<label class="flex min-h-11 cursor-pointer items-center gap-2 px-2 text-sm whitespace-nowrap text-surface-200 select-none">
					<input id="query-explain" type="checkbox" class="checkbox" name="explain" value="true"
						checked={form?.operation === 'recall' ? Boolean(form.explain) : false}/>
					<span>Explain<span class="sr-only sm:not-sr-only">&nbsp;ranking</span></span>
				</label>
				<label class="flex min-h-11 cursor-pointer items-center gap-2 px-2 text-sm whitespace-nowrap text-surface-200 select-none">
					<input id="query-include-inactive" type="checkbox" class="checkbox" name="include_inactive" value="true"
						checked={form?.operation === 'recall' ? Boolean(form.includeInactive) : false}/>
					<span>Include inactive</span>
				</label>
			</div>
		</form>
	{:else}
		<form method="POST" action="?/store" use:enhance={makeEnhancer('store')} aria-busy={actionBusy('store')} class="space-y-4" in:fly={{ y: 6, duration }}>
			<label class="label">
				<span>Memory content</span>
				<textarea bind:this={recordInput} bind:value={draft} id="record-content" class="textarea min-h-28" name="content" placeholder="What should your agents remember?" aria-keyshortcuts="Control+K Meta+K" required aria-invalid={storeContentError ? 'true' : undefined} aria-describedby={storeContentError ? 'home-form-error' : undefined}></textarea>
			</label>
			<div class="grid gap-4 md:grid-cols-[1fr_1fr_1fr_auto] md:items-end">
				<label class="label">
					<span>Memory kind</span>
					<select bind:value={kind} id="record-kind" class="select min-h-11" name="kind">
						{#each ['fact','preference','decision','procedure','observation','episode'] as option}
							<option value={option}>{option}</option>
						{/each}
					</select>
				</label>
				<label class="label">
					<span>Retention</span>
					<select bind:value={retention} id="record-retention" class="select min-h-11" name="retention">
						{#each ['normal','durable','ephemeral'] as option}<option>{option}</option>{/each}
					</select>
				</label>
				<div class="label">
					<label for="record-project">Project</label>
					<input bind:value={recordProject} id="record-project" type="text" class="input min-h-11" name="project" maxlength={MAX_PROJECT_FILTER_CHARS} aria-invalid={storeProjectError ? 'true' : undefined} aria-describedby={storeProjectError ? 'record-project-help home-form-error' : 'record-project-help'}/>
				</div>
				<p id="record-project-help" class="-mt-2.5 text-xs text-surface-300 md:col-start-3 md:row-start-2">Optional. Leave blank for global memory.</p>
				<button class="btn preset-filled-primary-400-600 min-h-11 md:col-start-4 md:row-start-1 md:self-end" disabled={actionBusy('store')}>{actionBusy('store') ? 'Saving…' : 'Save memory'}</button>
			</div>
			<input type="hidden" name="importance" value="0.5"/>
			<input type="hidden" name="confidence" value="0.8"/>
		</form>
	{/if}

	{#snippet entry(memory: (typeof data.memories)[number], result: boolean)}
		{@const provenance = formatProvenance(memory)}
		{@const date = dateLabel(memory)}
		{@const status = lifecycle(memory)}
		{@const audit = auditSummary(memory)}
		{@const isSuperseded = isSupersededMemory(memory)}
		{@const replacement = supersessionTarget(memory, 'superseded_by')}
		{@const scoreSummary = resolveRowScore(memory)}
		<article class="group flex min-w-0 items-start gap-4 py-5 sm:gap-5" in:fly={{y: 5, duration}}>
			<div class="hidden size-10 shrink-0 items-center justify-center rounded-base sm:flex {memory.category === 'emails' ? 'preset-tonal-secondary' : memory.category === 'obsidian' ? 'preset-tonal-tertiary' : 'preset-tonal-primary'}">
				<Icon name={categories[memory.category]?.icon ?? 'file'}/>
			</div>
			<div class="min-w-0 flex-1 space-y-2">
				<div class="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs sm:gap-x-3 sm:text-sm text-surface-300">
					{#if result}<span class="font-semibold text-primary-200">{categories[memory.category]?.title ?? memory.category}</span>{/if}
					{#if provenance}<span class="max-w-full truncate font-medium text-surface-100" title={provenance}>{provenance}</span>{/if}
					{#if date}<span>{date}</span>{/if}
					<span>#{String(memory.id).slice(0,12)}</span>
					{#if status === 'active'}
						<span class="sr-only items-center gap-1.5 sm:not-sr-only sm:inline-flex"><span class="size-1.5 rounded-full bg-success-400"></span>Active</span>
					{:else}
						<span class="badge {status === 'forgotten' ? 'preset-tonal-error' : 'preset-tonal-warning'}">{status}</span>
					{/if}
					{#if result && scoreSummary.label}
						{#if scoreSummary.badge}
							<span class="badge {scoreSummary.badgeTone === 'hybrid' ? 'preset-tonal-primary' : 'preset-tonal-surface'}">{scoreSummary.badge}</span>
						{/if}
						<span class="text-surface-300">{scoreSummary.label}</span>
						{#if scoreSummary.barWidth !== null}
							<meter aria-label="Ranking score" class="w-16" value={scoreSummary.barWidth / 100}></meter>
						{/if}
					{/if}
				</div>
				<a bind:this={memoryRowLinkEls[result ? `recall:${memory.id}` : String(memory.id)]} href={memoryHref(memory.category,memory.id)} class="line-clamp-3 leading-relaxed wrap-anywhere text-surface-100 transition-colors hover:text-primary-200 focus-visible:underline">{memory.document}</a>
				{#if audit || replacement}
					<p class="flex flex-wrap items-center gap-x-2 gap-y-1 text-sm wrap-anywhere text-surface-300">
						{#if audit}<span>{audit}</span>{/if}
						{#if replacement}
							<a class="text-primary-300 underline underline-offset-2 transition-colors hover:text-primary-200 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400" href={replacement.href}>
								superseded by {replacement.label} <span aria-hidden="true">→</span>
							</a>
						{/if}
					</p>
				{/if}
				{#if result && memory.explanation}
					{@const rowKey = `${memory.category}:${memory.id}`}
					{@const breakdownId = `breakdown-${memory.category}-${memory.id}`}
					{@const breakdownOpen = Boolean(expandedBreakdowns[rowKey])}
					<div>
						<button type="button" class="btn preset-tonal min-h-11 px-3 text-sm" aria-expanded={breakdownOpen} aria-controls={breakdownId} aria-label={contextualActionLabel('Score breakdown', [provenance, memory.document, '#' + String(memory.id).slice(0, 12)])} onclick={() => toggleBreakdown(rowKey)}>
							<span aria-hidden="true">{breakdownOpen ? '▾' : '▸'}</span> Score breakdown
						</button>
						{#if breakdownOpen}
							{@const breakdownMetrics = formatScoreBreakdown(memory.explanation)}
							<dl id={breakdownId} class="card preset-tonal-surface mt-3 grid grid-cols-2 gap-3 p-4 {breakdownMetrics.length > 5 ? 'sm:grid-cols-3 lg:grid-cols-[repeat(5,minmax(0,1fr))_auto]' : 'sm:grid-cols-5'}">
								{#each breakdownMetrics as metric}
									<div>
										<dt class="text-xs tracking-wide text-surface-400 uppercase">{metric.label}</dt>
										<dd class="text-sm tabular-nums {metric.tone === 'warning' ? 'font-semibold text-warning-300' : metric.highlight ? 'font-semibold text-primary-300' : 'text-surface-100'}">{metric.value}</dd>
									</div>
								{/each}
							</dl>
						{/if}
					</div>
				{/if}
			</div>
			{#if !result && status !== 'expired' && (status === 'active' || !isSuperseded)}
				{@const rowKey = itemKeyOf(memory.category, memory.id)}
				{@const rowPending = pendingItems.has(rowKey)}
				<details name="actions" class="relative shrink-0">
					<summary bind:this={memoryActionSummaryEls[String(memory.id)]} class="btn preset-tonal size-11 list-none px-0 text-lg" aria-label={'Actions for memory '+memory.id}>•••</summary>
					<div class="card preset-filled-surface-100-900 absolute right-0 z-10 mt-1 min-w-36 p-1 shadow-xl">
						{#each status === 'active' ? ['archive','forget'] : ['restore'] as action}
							<form method="POST" action={'?/'+action} use:enhance={makeEnhancer(action)} aria-busy={rowPending}>
								<input type="hidden" name="category" value={memory.category}/>
								<input type="hidden" name="id" value={memory.id}/>
								<button class="btn min-h-11 w-full justify-start capitalize hover:preset-tonal {action === 'forget' ? 'text-error-300' : ''}" disabled={rowPending}>{rowPending ? 'Working…' : action}</button>
							</form>
						{/each}
					</div>
				</details>
			{/if}
		</article>
	{/snippet}

	{#if form?.recallResults || actionBusy('recall')}
		<section class="mt-10" aria-labelledby="recall-results-heading" aria-live="polite" in:fly={{y:8,duration}}>
			<div class="flex flex-wrap items-center justify-between gap-3">
				<h2 id="recall-results-heading" class="shrink-0 text-xl font-semibold">Results {form?.recallResults?.length ?? ''}</h2>
				{#if recallDiagnostics}
					{@const summaryText = [recallDiagnostics.summary, recallDiagnostics.scope].filter(Boolean).join(' · ')}
					<div class="flex min-w-0 flex-1 flex-wrap items-center gap-2" data-testid="recall-diagnostics">
						{#if summaryText}
							<span class="text-xs text-surface-400 sm:text-sm">{summaryText}</span>
						{/if}
						{#each recallDiagnostics.warnings as warning}
							<span class="badge preset-tonal-warning">{warning}</span>
						{/each}
						{#each recallDiagnostics.drops ?? [] as drop}
							<span class="badge {drop.tone === 'warning' ? 'preset-tonal-warning' : 'preset-tonal'}">{drop.label}</span>
						{/each}
					</div>
				{/if}
				<a href="/" class="btn preset-tonal min-h-11 shrink-0 text-sm">Dismiss</a>
			</div>
			{#if actionBusy('recall')}
				{#each loadingRows as _}<div class="placeholder mt-4 h-14 motion-safe:animate-pulse"></div>{/each}
			{:else}
				{#if recallDegradation}
					<p role="status" data-testid="recall-degradation" class="mt-3 text-sm text-warning-300">{recallDegradation}</p>
				{/if}
				<div class="divide-y divide-surface-800">
					{#each form?.recallResults ?? [] as memory (memory.category+':'+memory.id)}
						{@render entry(memory,true)}
					{:else}
						<div class="py-8 space-y-1.5">
							<p class="text-surface-300">No matches found.</p>
							{#if inactiveDropHintCount > 0}
								<p class="text-sm text-warning-300" data-testid="inactive-drop-hint">
									Enable <span class="font-medium">Include inactive</span> above to search {inactiveDropHintCount} filtered inactive {inactiveDropHintCount === 1 ? 'memory' : 'memories'}.
								</p>
							{/if}
						</div>
					{/each}
				</div>
			{/if}
		</section>
	{/if}

	<section id="records" class="mt-10 scroll-mt-6 sm:mt-14" aria-labelledby="records-heading">
		<div class="flex flex-wrap items-center justify-between gap-2">
			<h2 id="records-heading" bind:this={recordsHeadingEl} tabindex="-1" class="text-lg font-semibold tracking-tight sm:text-2xl focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400">Recent memories</h2>
			<label class="flex min-h-11 cursor-pointer items-center gap-2 text-sm text-surface-200">
				<input type="checkbox" class="checkbox" checked={showInactiveChecked}
					onchange={handleShowInactiveToggle}/>
				Show inactive
			</label>
		</div>
		<div class="mt-3 flex flex-wrap items-end gap-3">
			<label class="flex min-w-0 flex-col gap-1 text-xs text-surface-300">
				<span>Lifecycle status</span>
				<select id="records-lifecycle-status" name="lifecycle_status" class="select min-h-11 min-w-0 text-sm"
					value={selectedLifecycleValue}
					onchange={(e) => handleLifecycleChange(e.currentTarget.value)}>
					<option value="" selected={selectedLifecycleValue === ''}>Active only</option>
					<option value="all" selected={selectedLifecycleValue === 'all'}>All statuses</option>
					{#each LIFECYCLE_STATUS_VALUES as status}
						<option value={status} selected={selectedLifecycleValue === status}>{status.charAt(0).toUpperCase() + status.slice(1)}</option>
					{/each}
				</select>
			</label>
			<form method="GET" action="/#records" onsubmit={handleRecordsProjectSubmit} class="flex min-w-0 flex-1 flex-wrap items-end gap-2 sm:flex-initial">
				<input type="hidden" name="category" value={data.category}/>
				{#if data.lifecycleStatus}
					<input type="hidden" name="lifecycle_status" value={data.lifecycleStatus}/>
				{:else}
					<input type="hidden" name="inactive" value={String(data.includeInactive)}/>
				{/if}
				<label class="flex min-w-0 flex-1 flex-col gap-1 text-xs text-surface-300 sm:w-52 sm:flex-initial">
					<span>Project</span>
					<input id="records-project" type="text" class="input min-h-11 min-w-0 text-sm" name="project"
						maxlength={MAX_PROJECT_FILTER_CHARS} placeholder="Filter by project…" bind:value={recordsProject}
						bind:this={recordsProjectInput}/>
				</label>
				<button type="submit" class="btn preset-tonal min-h-11 text-sm">Apply</button>
				{#if data.project}
					<button type="button" class="btn preset-tonal min-h-11 text-sm" onclick={clearRecordsProject}>Clear</button>
				{/if}
			</form>
		</div>
		<nav aria-label="Memory categories" class="mt-3 flex flex-wrap justify-between sm:justify-start sm:gap-1 border-b border-surface-800 pb-4">
			{#each data.categories as cat}
				<a class="btn min-h-11 px-1 text-sm font-medium sm:px-3 {data.category === cat ? 'preset-tonal-primary' : 'text-surface-200 hover:preset-tonal'}"
					href={buildRecordsHref({ category: cat, includeInactive: data.includeInactive, lifecycleStatus: data.lifecycleStatus, project: data.project })}
					aria-current={data.category === cat ? 'page' : undefined}
					data-sveltekit-noscroll>{#if cat === 'documents'}<span class="sm:hidden">Docs</span><span class="hidden sm:inline">Documents</span>{:else}{categoryInfo(cat).title}{/if}</a>
			{/each}
			{#if isNavigatingRecords}
				<span role="status" class="ml-auto self-center text-xs text-surface-300">Loading…</span>
			{/if}
		</nav>
		<div class="divide-y divide-surface-800 transition-opacity duration-150 {isNavigatingRecords ? 'opacity-60' : ''}" aria-busy={isNavigatingRecords || pendingItems.size > 0}>
			{#each displayedMemories as memory (memory.id)}
				{@render entry(memory,false)}
			{:else}
				<p class="py-16 text-center text-surface-300">{formatRecordsEmptyMessage({ categoryTitle: categoryInfo(data.category).title, includeInactive: data.includeInactive, lifecycleStatus: data.lifecycleStatus, project: data.project })}</p>
			{/each}
		</div>
	</section>
</main>
