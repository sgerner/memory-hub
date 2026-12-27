<script lang="ts">
	import { page } from '$app/state';
	import { base } from '$app/paths';
	import { getBackupErrorSuggestion } from '$lib/backup-ui';
	import { setMemoryCategories } from '$lib/categories';
	import { untrack } from 'svelte';
	import { fade } from 'svelte/transition';
	import '../app.css';

	import Icon from '$lib/Icon.svelte';
	import { prefersReducedMotion } from 'svelte/motion';
	import { slide } from 'svelte/transition';
	import type { QueueStatus } from './api/queue-status/+server';

	let { data, children } = $props();
	// Runs before child pages render, on the server and during hydration.
	untrack(() => {
		if (data?.memoryCategories) setMemoryCategories(data.memoryCategories);
	});
	let expanded = $state(false);
	let queueStatus = $state<QueueStatus | null>(null);
	let queueStatusLoading = $state(false);
	let queueStatusError = $state(false);
	let queueStatusController: AbortController | null = null;
	let queueStatusRequestId = 0;

	function abortQueueStatusRequest() {
		queueStatusController?.abort();
		queueStatusController = null;
	}

	async function loadQueueStatus() {
		abortQueueStatusRequest();
		const controller = new AbortController();
		queueStatusController = controller;
		const requestId = ++queueStatusRequestId;
		queueStatusLoading = true;
		queueStatusError = false;
		try {
			const response = await fetch(`${base}/api/queue-status`, {
				signal: controller.signal,
				headers: { accept: 'application/json' }
			});
			if (requestId !== queueStatusRequestId) return;
			if (!response.ok) {
				queueStatus = null;
				queueStatusError = true;
				return;
			}
			const payload = (await response.json()) as QueueStatus;
			if (requestId !== queueStatusRequestId) return;
			if (payload?.totals) {
				queueStatus = payload;
				queueStatusError = false;
			} else {
				queueStatus = null;
				queueStatusError = true;
			}
		} catch (err) {
			if (err instanceof DOMException && err.name === 'AbortError') return;
			if (requestId !== queueStatusRequestId) return;
			queueStatus = null;
			queueStatusError = true;
		} finally {
			if (requestId === queueStatusRequestId) {
				queueStatusLoading = false;
			}
		}
	}

	function toggleStatusDrawer() {
		expanded = !expanded;
		if (expanded) {
			void loadQueueStatus();
		} else {
			abortQueueStatusRequest();
			queueStatusLoading = false;
		}
	}

	$effect(() => {
		if (page.url.pathname !== '/') {
			expanded = false;
			abortQueueStatusRequest();
			queueStatusLoading = false;
		}
	});
	const nav = [
		{ href: '/', label: 'Memory', icon: 'hub' },
		{ href: '/personal', label: 'Personal', icon: 'personal' },
		{ href: '/mail', label: 'Mail', icon: 'mail' },
		{ href: '/access', label: 'Access', icon: 'access' },
		{ href: '/settings', label: 'Settings', icon: 'settings' }
	] as const;
	const workers: import("$lib/server/observability").ObservabilityCard[] = $derived(page.data.observability ?? []);
	const issues = $derived(workers.filter((w) => w.data?.status === 'error'));
	const duration = $derived(prefersReducedMotion.current ? 0 : 180);

	function getWorkerSuggestion(label: string, error?: string): string {
		const err = (error ?? '').toLowerCase();
		const l = label.toLowerCase();
		if (l.includes('email')) {
			if (err.includes('password') || err.includes('auth') || err.includes('login') || err.includes('credential')) {
				return "Please check and update your IMAP password under 'Email Ingestion' in Settings.";
			}
			return "Check IMAP host, port, security credentials, or connection settings under 'Email Ingestion' in Settings.";
		}
		if (l.includes('github')) {
			return "Verify that your GitHub Personal Access Token is correct and active under 'File Ingestion' in Settings.";
		}
		if (l.includes('obsidian')) {
			return "Check that your Obsidian Vault directory path is correct and accessible on the local system.";
		}
		if (l.includes('docs') || l.includes('document')) {
			return "Ensure the directory paths listed under 'Documents Ingestion' exist on the host filesystem and are readable.";
		}
		if (l.includes('enrich')) {
			return "Check your primary/fallback API tokens under 'Enrichment' in Settings, or verify model endpoints.";
		}
		if (l.includes('backup')) {
			return getBackupErrorSuggestion(error);
		}
		return "Please verify the credentials, connection settings, or review the stack docker container logs.";
	}

	const formatBacklog = (value?: number | null) => {
		const count = Number(value ?? 0);
		if (!Number.isFinite(count)) return '0';
		if (count >= 1000) return `${(count / 1000).toFixed(count >= 100000 ? 0 : 1).replace(/\.0$/, '')}k`;
		return String(count);
	};
</script>

<svelte:head>
	<meta name="color-scheme" content="dark" />
</svelte:head>

<a class="sr-only focus:not-sr-only focus:fixed focus:top-2 focus:left-2 focus:z-50 focus:preset-filled focus:p-3" href="#main-content">Skip to main content</a>
<div class="mx-auto min-h-dvh max-w-screen-2xl lg:grid lg:grid-cols-[15rem_minmax(0,1fr)]">
	<header class="flex items-center justify-between gap-3 px-5 py-4 lg:sticky lg:top-0 lg:h-dvh lg:flex-col lg:items-stretch lg:justify-start lg:gap-10 lg:border-r lg:border-surface-800 lg:p-6 lg:pt-10">
		<a href="/" class="flex items-center gap-3 text-lg font-semibold tracking-tight lg:px-2">
			<img src="{base}/favicon.svg" alt="" class="size-8" width="32" height="32" />
			Memory Hub
		</a>
		<nav aria-label="Primary" class="fixed inset-x-0 bottom-0 z-40 flex justify-around border-t border-surface-800 bg-surface-950 px-1 pt-1 pb-[max(env(safe-area-inset-bottom),0.25rem)] lg:static lg:flex-col lg:gap-2 lg:border-0 lg:p-0">
			{#each nav.filter(item => item.href !== '/mail' || page.data.mailEnabled) as item}
				{@const active = page.url.pathname === item.href || (item.href === '/' && page.url.pathname.startsWith('/memories/'))}
				<a href={item.href} aria-current={active ? 'page' : undefined}
					class="btn min-h-12 flex-1 flex-col gap-1 px-1 py-2 text-xs font-medium lg:flex-row lg:justify-start lg:gap-3 lg:px-4 lg:text-base {active ? 'preset-tonal-primary' : 'text-surface-200 hover:preset-tonal'}">
					<Icon name={item.icon} />{item.label}
				</a>
			{/each}
		</nav>
		{#if page.url.pathname === '/'}
			<button type="button" class="btn min-h-11 px-2 text-sm lg:mt-auto lg:justify-start lg:px-4 {page.data.backendError || issues.length ? 'preset-tonal-error' : 'preset-tonal'}" aria-expanded={expanded} aria-controls="health" onclick={toggleStatusDrawer}>
				<Icon name="activity" size={18} />
				{page.data.backendError ? 'Offline' : issues.length ? 'Worker errors' : 'Gateway online'}
			</button>
		{/if}
	</header>
	<div class="min-w-0 px-5 pt-5 pb-[calc(7rem+env(safe-area-inset-bottom))] sm:px-9 lg:px-14 lg:py-12 xl:px-20">
		{#if page.url.pathname === '/'}
			<aside id="health" aria-label="System status" class="mx-auto max-w-5xl">
				{#if expanded}
					<section class="mb-8 space-y-3 border-b border-surface-800 pb-6" transition:slide={{ duration }}>
						<p class="text-xl font-semibold">System status</p>
						{#if queueStatusLoading}
							<p class="text-sm text-surface-300">Loading queue status…</p>
						{:else if queueStatusError}
							<p class="text-sm text-surface-300">Queue status is temporarily unavailable.</p>
						{:else if queueStatus?.totals}
							<p class="text-sm text-surface-200">Pending embeddings · {formatBacklog(queueStatus.totals.embedding_pending)} &nbsp; Pending enrichment · {formatBacklog(queueStatus.totals.enrichment_pending)}</p>
						{/if}
						<ul class="grid gap-3 text-sm sm:grid-cols-2">
							{#each workers as entry}
								<li class="flex items-center justify-between gap-2">{entry.label}<span class="badge preset-tonal">{entry.data?.status ?? 'unknown'}</span></li>
							{/each}
						</ul>
					</section>
				{/if}
				{#each issues as entry}
					<div role="alert" class="card preset-tonal-error mb-4 space-y-2 p-4 text-sm wrap-anywhere" transition:fade={{ duration }}>
						<strong>{entry.label} {entry.data?.current_account ?? ''}</strong>
						<p>{entry.data?.last_error || 'An unexpected error was reported.'}</p>
						<p>{getWorkerSuggestion(entry.label, entry.data?.last_error)}</p>
						<a href="/settings" class="underline">Update settings</a>
					</div>
				{/each}
			</aside>
		{/if}
		{@render children()}
	</div>
</div>
