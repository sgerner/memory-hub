<script lang="ts">
	import { enhance } from '$app/forms';
	import { afterNavigate, pushState } from '$app/navigation';
	import { page } from '$app/state';
	import { contextualActionLabel } from '$lib/a11y-links';
	import { flattenBackupManifest } from '$lib/backup-ui';
	import { toDomIdSlug } from '$lib/dom-id';
	import {
		buildSettingsBrowseHref,
		normalizeBrowserPath,
		resolveBrowserPathFromUrl,
		shouldInterceptBrowseClick,
		type BrowserRoot
	} from '$lib/settings-browser-navigation';
	import EnrichmentProvider from './EnrichmentProvider.svelte';
	import type { DirectoryBrowser } from '$lib/server/filesystem-browser';
	import { onMount, tick, untrack } from 'svelte';
	import { prefersReducedMotion } from 'svelte/motion';
	import { fade } from 'svelte/transition';

	let { data, form } = $props();
	let pendingAction = $state<string | null>(null);
	let currentUrl = $state(untrack(() => new URL(page.url.href)));
	let openSections = $state<string[]>(
		untrack(() => (data.documentBrowser.loaded || data.obsidianBrowser.loaded ? ['sources'] : []))
	);
	let loadedBrowsers = $state<{
		documents: DirectoryBrowser | null;
		obsidian: DirectoryBrowser | null;
	}>({
		documents: null,
		obsidian: null
	});
	let loadingBrowsers = $state<{ documents: boolean; obsidian: boolean }>({
		documents: false,
		obsidian: false
	});
	let documentsHeadingEl = $state<HTMLParagraphElement | undefined>();
	let obsidianHeadingEl = $state<HTMLParagraphElement | undefined>();
	let emailAccountSummaryEls = $state<Record<string, HTMLElement | undefined>>({});
	let addEmailAccountSummaryEl = $state<HTMLElement | undefined>();
	let documentSourceRemoveEls = $state<Record<string, HTMLButtonElement | undefined>>({});
	let documentsIngestionHeadingEl = $state<HTMLHeadingElement | undefined>();
	let sourcesDetailsEl = $state<HTMLDetailsElement | undefined>();
	const initialSourcesOpen = untrack(
		() => data.documentBrowser.loaded || data.obsidianBrowser.loaded
	);
	const browserRequestIds: Record<BrowserRoot, number> = { documents: 0, obsidian: 0 };
	const browserControllers: Record<BrowserRoot, AbortController | null> = {
		documents: null,
		obsidian: null
	};

	function abortBrowserRequest(root: BrowserRoot) {
		browserControllers[root]?.abort();
		browserControllers[root] = null;
	}

	const documentBrowser = $derived(loadedBrowsers.documents ?? data.documentBrowser);
	const obsidianBrowser = $derived(loadedBrowsers.obsidian ?? data.obsidianBrowser);
	const defaultDocumentPath = $derived(
		normalizeBrowserPath(data.documentSettings.source_paths[0] || '')
	);
	const defaultObsidianPath = $derived(
		normalizeBrowserPath(data.obsidianSettings.vault_path || '')
	);

	const defaultPathForRoot = (root: BrowserRoot) =>
		root === 'documents' ? defaultDocumentPath : defaultObsidianPath;

	const browserHref = (root: BrowserRoot, targetPath: string) =>
		buildSettingsBrowseHref(currentUrl, root, targetPath, defaultPathForRoot(root));

	const makeEnhancer = (action: string) => {
		return ({ submitter }: { submitter: HTMLElement | null }) => {
			pendingAction = action;
			return async ({ update }: { update: () => Promise<void> }) => {
				try {
					await update();
				} finally {
					pendingAction = null;
				}
				await tick();
				if (
					document.activeElement === document.body &&
					submitter instanceof HTMLElement &&
					submitter.isConnected
				) {
					submitter.focus();
				}
			};
		};
	};

	const enhanceEmailAccount = (accountName: string) => {
		const action = `email-${accountName}`;
		return ({
			formData,
			submitter
		}: {
			formData: FormData;
			submitter: HTMLElement | null;
		}) => {
			pendingAction = action;
			const modeValues = formData
				.getAll('mode')
				.map((value) => String(value).trim())
				.filter(Boolean);
			const isDelete = (modeValues.length > 0 ? modeValues[modeValues.length - 1] : 'save') === 'delete';
			const nextName = String(formData.get('name') ?? '').trim();
			const removedIndex = isDelete
				? data.emailAccounts.findIndex((account: { name: string }) => account.name === accountName)
				: -1;
			return async ({
				update,
				result
			}: {
				update: () => Promise<void>;
				result: { type: string };
			}) => {
				try {
					await update();
				} finally {
					pendingAction = null;
				}
				await tick();
				if (document.activeElement !== document.body) return;
				if (!isDelete) {
					if (result.type === 'success' && nextName && nextName !== accountName) {
						const renamedSummary = emailAccountSummaryEls[nextName];
						if (renamedSummary?.isConnected) {
							renamedSummary.focus();
							return;
						}
					}
					if (submitter instanceof HTMLElement && submitter.isConnected) {
						submitter.focus();
					}
					return;
				}
				if (result.type === 'success') {
					const remaining = data.emailAccounts;
					const targetIndex =
						removedIndex >= 0 ? Math.min(removedIndex, remaining.length - 1) : 0;
					const nextAccount = remaining[targetIndex];
					const nextSummary = nextAccount ? emailAccountSummaryEls[nextAccount.name] : undefined;
					if (nextSummary?.isConnected) {
						nextSummary.focus();
					} else if (addEmailAccountSummaryEl?.isConnected) {
						addEmailAccountSummaryEl.focus();
					}
				} else if (submitter instanceof HTMLElement && submitter.isConnected) {
					submitter.focus();
				}
			};
		};
	};

	const enhanceDocumentSourceRemove = (source: string) => {
		const action = `remove-source-${source}`;
		return ({ submitter }: { submitter: HTMLElement | null }) => {
			pendingAction = action;
			const removedIndex = data.documentSettings.source_paths.indexOf(source);
			return async ({
				update,
				result
			}: {
				update: () => Promise<void>;
				result: { type: string };
			}) => {
				try {
					await update();
				} finally {
					pendingAction = null;
				}
				await tick();
				if (result.type === 'success') {
					const remaining = data.documentSettings.source_paths;
					const targetIndex =
						removedIndex >= 0 ? Math.min(removedIndex, remaining.length - 1) : 0;
					const nextSource = remaining[targetIndex];
					const nextButton = nextSource ? documentSourceRemoveEls[nextSource] : undefined;
					if (nextButton?.isConnected) {
						nextButton.focus();
					} else if (documentsIngestionHeadingEl?.isConnected) {
						documentsIngestionHeadingEl.focus();
					}
				} else if (submitter instanceof HTMLElement && submitter.isConnected) {
					submitter.focus();
				}
			};
		};
	};

	const actionBusy = (...actions: string[]) => actions.includes(pendingAction ?? '');
	const workerById = (id: string) => data.workerSettings.find((w: { id: string }) => w.id === id);
	const enrichmentSummary = () => {
		const connection = data.enrichmentConnection;
		if (connection.type === 'chatgpt') return `ChatGPT subscription, ${connection.model_name}`;
		if (connection.type === 'api_key') return `${connection.provider_name}, ${connection.model_name}`;
		const active = data.enrichmentSecretDefinitions.filter((s: { configured: boolean }) => s.configured).length;
		return `Server defaults, ${active} of ${data.enrichmentSecretDefinitions.length} tokens active`;
	};

	function focusExplorerHeading(root: BrowserRoot) {
		const heading = root === 'documents' ? documentsHeadingEl : obsidianHeadingEl;
		if (heading?.isConnected) {
			heading.focus();
		}
	}

	async function fetchBrowser(
		root: BrowserRoot,
		targetPath: string,
		offset = 0,
		limit?: number,
		focusHeading = false
	) {
		abortBrowserRequest(root);
		const controller = new AbortController();
		browserControllers[root] = controller;
		const requestId = ++browserRequestIds[root];
		const current = root === 'documents' ? documentBrowser : obsidianBrowser;
		if (focusHeading && !current.loaded) {
			focusExplorerHeading(root);
		}
		loadingBrowsers[root] = true;
		const params = new URLSearchParams({
			root,
			path: targetPath,
			offset: String(Math.max(0, offset))
		});
		if (limit !== undefined) {
			params.set('limit', String(limit));
		}

		try {
			const response = await fetch(`/settings/browse?${params.toString()}`, {
				signal: controller.signal
			});
			if (!response.ok) {
				throw new Error(`Could not load directories (${response.status}).`);
			}
			const payload = (await response.json()) as DirectoryBrowser;
			if (requestId === browserRequestIds[root]) {
				loadedBrowsers[root] = payload;
			}
		} catch (error) {
			if (
				(error instanceof DOMException && error.name === 'AbortError') ||
				controller.signal.aborted
			) {
				// Let finally clear loading state and restore heading focus below if no newer request replaced this one.
			} else if (requestId === browserRequestIds[root]) {
				const latest = root === 'documents' ? documentBrowser : obsidianBrowser;
				loadedBrowsers[root] = {
					...latest,
					loaded: true,
					entries: [],
					totalCount: 0,
					hasMore: false,
					error: error instanceof Error ? error.message : 'Could not load directories.'
				};
			}
		} finally {
			if (browserControllers[root] === controller) {
				browserControllers[root] = null;
			}
			if (requestId === browserRequestIds[root]) {
				loadingBrowsers[root] = false;
			}
		}

		if (focusHeading && requestId === browserRequestIds[root]) {
			await tick();
			if (requestId === browserRequestIds[root]) {
				focusExplorerHeading(root);
			}
		}
	}

	function ensureBrowsersLoaded() {
		const docsDesired = resolveBrowserPathFromUrl(currentUrl, 'documents', defaultDocumentPath);
		const obsidianDesired = resolveBrowserPathFromUrl(currentUrl, 'obsidian', defaultObsidianPath);
		const tasks: Promise<void>[] = [];
		if (
			(!documentBrowser.loaded || documentBrowser.currentPath !== docsDesired) &&
			!loadingBrowsers.documents
		) {
			tasks.push(fetchBrowser('documents', docsDesired, 0, documentBrowser.limit));
		}
		if (
			(!obsidianBrowser.loaded || obsidianBrowser.currentPath !== obsidianDesired) &&
			!loadingBrowsers.obsidian
		) {
			tasks.push(fetchBrowser('obsidian', obsidianDesired, 0, obsidianBrowser.limit));
		}
		if (tasks.length > 0) {
			void Promise.all(tasks);
		}
	}

	function syncBrowserToPath(root: BrowserRoot, desiredPath: string) {
		const current = root === 'documents' ? documentBrowser : obsidianBrowser;
		const serverBrowser = root === 'documents' ? data.documentBrowser : data.obsidianBrowser;
		if (!openSections.includes('sources') && !current.loaded) {
			return;
		}
		if (current.loaded && current.currentPath === desiredPath && current.error === null) {
			return;
		}
		if (
			serverBrowser.loaded &&
			serverBrowser.currentPath === desiredPath &&
			serverBrowser.error === null
		) {
			abortBrowserRequest(root);
			browserRequestIds[root] += 1;
			loadingBrowsers[root] = false;
			loadedBrowsers[root] = null;
			return;
		}
		void fetchBrowser(root, desiredPath, 0, current.limit);
	}

	function syncBrowsersToUrl(nextUrl: URL) {
		currentUrl = nextUrl;
		const hasDocs = nextUrl.searchParams.has('docs_path');
		const hasObsidian = nextUrl.searchParams.has('obsidian_path');
		if ((hasDocs || hasObsidian) && !openSections.includes('sources')) {
			openSections = [...openSections, 'sources'];
		}
		if ((hasDocs || hasObsidian) && sourcesDetailsEl && !sourcesDetailsEl.open) {
			sourcesDetailsEl.open = true;
		}
		if (openSections.includes('sources')) {
			if (hasDocs || documentBrowser.loaded) {
				syncBrowserToPath(
					'documents',
					resolveBrowserPathFromUrl(nextUrl, 'documents', defaultDocumentPath)
				);
			}
			if (hasObsidian || obsidianBrowser.loaded) {
				syncBrowserToPath(
					'obsidian',
					resolveBrowserPathFromUrl(nextUrl, 'obsidian', defaultObsidianPath)
				);
			}
		}
	}

	function handleSectionToggle(section: string, isOpen: boolean) {
		const has = openSections.includes(section);
		if (isOpen && !has) {
			openSections = [...openSections, section];
		} else if (!isOpen && has) {
			openSections = openSections.filter((s) => s !== section);
		}
		if (isOpen && section === 'sources') {
			ensureBrowsersLoaded();
		}
	}

	function handleLoadDirectories(root: BrowserRoot) {
		const current = root === 'documents' ? documentBrowser : obsidianBrowser;
		const targetPath = resolveBrowserPathFromUrl(currentUrl, root, defaultPathForRoot(root));
		void fetchBrowser(root, targetPath, 0, current.limit, true);
	}

	function handleBrowseClick(event: MouseEvent, root: BrowserRoot, targetPath: string) {
		if (!shouldInterceptBrowseClick(event)) {
			return;
		}
		event.preventDefault();
		const current = root === 'documents' ? documentBrowser : obsidianBrowser;
		const nextHref = browserHref(root, targetPath);
		const nextUrl = new URL(nextHref, currentUrl.origin);
		if (nextUrl.href !== window.location.href) {
			pushState(nextHref, page.state);
		}
		currentUrl = nextUrl;
		void fetchBrowser(root, targetPath, 0, current.limit, true);
	}

	function handlePageChange(root: BrowserRoot, nextOffset: number) {
		if (loadingBrowsers[root]) {
			return;
		}
		const current = root === 'documents' ? documentBrowser : obsidianBrowser;
		const clampedOffset = Math.max(0, nextOffset);
		if (
			clampedOffset === current.offset ||
			(clampedOffset > current.offset && !current.hasMore) ||
			clampedOffset >= current.totalCount
		) {
			return;
		}
		void fetchBrowser(root, current.currentPath, clampedOffset, current.limit);
	}

	function pageRangeLabel(browser: DirectoryBrowser): string {
		const start = browser.entries.length === 0 ? 0 : browser.offset + 1;
		const end = browser.offset + browser.entries.length;
		return `Showing ${start}–${end} of ${browser.totalCount}`;
	}

	afterNavigate(({ type }) => {
		if (type !== 'enter') {
			syncBrowsersToUrl(new URL(page.url.href));
		}
	});

	onMount(() => {
		const handlePopState = () => {
			syncBrowsersToUrl(new URL(window.location.href));
		};
		window.addEventListener('popstate', handlePopState);
		return () => {
			abortBrowserRequest('documents');
			abortBrowserRequest('obsidian');
			window.removeEventListener('popstate', handlePopState);
		};
	});
</script>

<svelte:head>
	<title>Settings — Memory Hub</title>
</svelte:head>

<main id="main-content" tabindex="-1" class="mx-auto w-full max-w-5xl min-w-0">
	<header class="mb-10">
		<p class="text-sm font-medium tracking-wide text-primary-300">System</p>
		<h1 class="mt-2 text-3xl font-semibold tracking-tight text-surface-100">Settings</h1>
		<p class="mt-3 max-w-xl text-sm leading-relaxed text-surface-300">
			Enrichment tokens, ingestion sources, worker parameters, and backups.
		</p>
	</header>

	{#if form && 'message' in form && form.message}
		<div
			class="preset-tonal-primary mb-8 rounded-container px-4 py-3 text-sm"
			role="status"
			transition:fade={{ duration: prefersReducedMotion.current ? 0 : 160 }}
		>
			{form.message}
		</div>
	{/if}

	<div class="divide-y divide-surface-800 border-y border-surface-800">

		<!-- Section 1: Enrichment -->
		<details class="group">
			<summary class="flex w-full cursor-pointer list-none items-center justify-between gap-4 px-1 py-6 text-left focus-visible:outline-2 focus-visible:outline-primary-400 [&::-webkit-details-marker]:hidden">
				<h2 class="m-0 min-w-0 font-normal">
					<span class="block text-sm font-medium uppercase tracking-wider text-surface-300">Enrichment</span>
					<span class="mt-1 block text-xl font-semibold tracking-tight text-surface-100">Provider & Parameters</span>
					<span class="mt-1 block text-sm text-surface-300">{enrichmentSummary()}</span>
				</h2>
				<span class="shrink-0 text-surface-300 transition-transform duration-200 group-open:rotate-180">
					<svg class="h-5 w-5" fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden="true"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="1.5" d="M19 9l-7 7-7-7" /></svg>
				</span>
			</summary>

			<div class="space-y-10 pb-8">

					<EnrichmentProvider connection={data.enrichmentConnection} initialStatus={data.enrichmentStatus} />

					<!-- Server default tokens -->
					<div class="border-t border-surface-800 pt-8">
						<h3 class="text-base font-semibold tracking-tight text-surface-100">Server Default Tokens</h3>
						<div class="mt-2 divide-y divide-surface-800">
							{#each data.enrichmentSecretDefinitions as secret}
								<div class="py-6">
									<div class="flex flex-wrap items-start justify-between gap-3">
										<div class="min-w-0">
											<p id="secret-{secret.key}-title" class="text-sm font-semibold text-surface-100">{secret.label}</p>
											<p id="secret-{secret.key}-desc" class="mt-1 text-sm leading-relaxed text-surface-300">{secret.description}</p>
										</div>
										<span class="badge {secret.configured ? 'preset-tonal-success' : 'preset-tonal-warning'}">
											{secret.configured ? 'active' : 'missing'}
										</span>
									</div>
									<form
										method="POST"
										action="?/secret"
										use:enhance={makeEnhancer(`secret-${secret.key}`)}
										class="mt-4"
										aria-labelledby="secret-{secret.key}-title"
										aria-busy={actionBusy(`secret-${secret.key}`)}
									>
										<input type="hidden" name="key" value={secret.key} />
										<fieldset class="m-0 min-w-0 border-0 p-0">
											<legend class="sr-only">{secret.label}</legend>
											<div class="flex flex-wrap items-end gap-3">
												<div class="min-w-56 flex-1">
													<label class="mb-1.5 block text-sm font-medium text-surface-300" for="secret-{secret.key}">New {secret.label.toLowerCase()}</label>
													<input
														id="secret-{secret.key}"
														aria-describedby="secret-{secret.key}-desc"
														class="input"
														type="password"
														name="value"
														autocomplete="new-password"
														placeholder={secret.configured ? '••••••••••••••••' : 'Enter API token…'}
													/>
												</div>
												<button
													class="btn preset-filled-primary-500"
													type="submit"
													aria-label="Save {secret.label}"
													disabled={actionBusy(`secret-${secret.key}`)}
												>
													{actionBusy(`secret-${secret.key}`) ? '…' : 'save'}
												</button>
												<button
													class="btn preset-tonal-error"
													type="submit"
													name="secret_action"
													value="delete"
													formnovalidate
													aria-label="Clear {secret.label}"
													disabled={actionBusy(`secret-${secret.key}`)}
												>
													clear
												</button>
											</div>
										</fieldset>
									</form>
								</div>
							{/each}
						</div>
					</div>

					<!-- Enrichment Worker Parameters -->
					{#if workerById('enrichment')}
						{@const enrichmentWorker = workerById('enrichment')!}
						<div class="border-t border-surface-800 pt-8">
							<h3 class="text-base font-semibold tracking-tight text-surface-100">Enrichment Parameters</h3>
							<form
								method="POST"
								action="?/worker_settings"
								use:enhance={makeEnhancer('worker-enrichment')}
								class="mt-2 divide-y divide-surface-800"
								aria-busy={actionBusy('worker-enrichment')}
							>
								<input type="hidden" name="worker" value={enrichmentWorker.id} />
								{#each enrichmentWorker.fields as field}
									<div class="flex flex-wrap items-center justify-between gap-3 py-4">
										<div class="min-w-0">
											<label class="block text-sm font-medium text-surface-100" for="enrichment-{field.key}">{field.label}</label>
											<p id="enrichment-{field.key}-desc" class="mt-1 text-sm text-surface-300">{field.description}</p>
										</div>
										<div>
											{#if field.type === 'number'}
												<input
													id="enrichment-{field.key}"
													aria-describedby="enrichment-{field.key}-desc"
													class="input w-28 text-center"
													type="number"
													name={field.key}
													value={enrichmentWorker.values[field.key]}
													min={field.min}
													max={field.max}
													required
												/>
											{:else}
												<select
													id="enrichment-{field.key}"
													aria-describedby="enrichment-{field.key}-desc"
													class="select w-44"
													name={field.key}
												>
													{#each field.options ?? [] as option}
														<option value={option} selected={option === enrichmentWorker.values[field.key]}>{option}</option>
													{/each}
												</select>
											{/if}
										</div>
									</div>
								{/each}
								<div class="flex justify-end pt-6">
									<button class="btn preset-filled-primary-500" type="submit" disabled={actionBusy('worker-enrichment')}>
										{actionBusy('worker-enrichment') ? '…' : 'save parameters'}
									</button>
								</div>
							</form>
						</div>
					{/if}

			</div>
		</details>

		<!-- Section 2: Email -->
		<details class="group">
			<summary class="flex w-full cursor-pointer list-none items-center justify-between gap-4 px-1 py-6 text-left focus-visible:outline-2 focus-visible:outline-primary-400 [&::-webkit-details-marker]:hidden">
				<h2 class="m-0 min-w-0 font-normal">
					<span class="block text-sm font-medium uppercase tracking-wider text-surface-300">Email Ingestion</span>
					<span class="mt-1 block text-xl font-semibold tracking-tight text-surface-100">IMAP Accounts</span>
					<span class="mt-1 block text-sm text-surface-300">{data.emailAccounts.length} account{data.emailAccounts.length === 1 ? '' : 's'} configured</span>
				</h2>
				<span class="shrink-0 text-surface-300 transition-transform duration-200 group-open:rotate-180">
					<svg class="h-5 w-5" fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden="true"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="1.5" d="M19 9l-7 7-7-7" /></svg>
				</span>
			</summary>

			<div class="pb-8">
					<div class="divide-y divide-surface-800">
					{#each data.emailAccounts as account, i (account.name)}
						{@const accountId = toDomIdSlug(account.name, i)}
						<details class="group">
							<summary
								bind:this={emailAccountSummaryEls[account.name]}
								class="flex cursor-pointer list-none items-center justify-between gap-4 py-5 focus-visible:outline-2 focus-visible:outline-primary-400 [&::-webkit-details-marker]:hidden"
							>
								<span class="min-w-0">
									<span id="imap-{accountId}-title" class="block text-sm font-semibold text-surface-100">{account.name}</span>
									<span class="mt-1 block truncate font-mono text-sm text-surface-300">
										{account.host}:{account.port ?? 993} · {account.ssl === false ? 'plain' : 'ssl/tls'} · {account.user}
									</span>
								</span>
								<span class="shrink-0 text-sm font-medium text-primary-300">configure</span>
							</summary>
							<form
								method="POST"
								action="?/email_account"
								use:enhance={enhanceEmailAccount(account.name)}
								class="pb-6"
								aria-labelledby="imap-{accountId}-title"
								aria-busy={actionBusy(`email-${account.name}`)}
							>
								<input type="hidden" name="mode" value="save" />
								<input type="hidden" name="original_name" value={account.name} />
								<fieldset class="m-0 min-w-0 border-0 p-0">
									<legend class="sr-only">{account.name}</legend>
									<div class="grid gap-4">
										<div class="grid gap-4 sm:grid-cols-2">
											<div><label class="mb-1.5 block text-sm font-medium text-surface-300" for="ename-{accountId}">Account Name</label><input id="ename-{accountId}" class="input" name="name" value={account.name} required /></div>
											<div><label class="mb-1.5 block text-sm font-medium text-surface-300" for="ehost-{accountId}">IMAP Host</label><input id="ehost-{accountId}" class="input" name="host" value={account.host} required /></div>
											<div><label class="mb-1.5 block text-sm font-medium text-surface-300" for="euser-{accountId}">Username</label><input id="euser-{accountId}" class="input" name="user" autocomplete="username" value={account.user} required /></div>
											<div><label class="mb-1.5 block text-sm font-medium text-surface-300" for="eport-{accountId}">IMAP Port</label><input id="eport-{accountId}" class="input" type="number" name="port" min="1" max="65535" value={account.port ?? 993} required /></div>
											<div><label class="mb-1.5 block text-sm font-medium text-surface-300" for="efolder-{accountId}">Folder Filter</label><input id="efolder-{accountId}" class="input" name="folder" value={account.folder ?? ''} placeholder="INBOX" /></div>
											<div class="flex items-center gap-2.5 self-end pb-2">
												<input id="essl-{accountId}" class="checkbox" type="checkbox" name="ssl" checked={account.ssl ?? true} />
												<label class="text-sm font-medium text-surface-300" for="essl-{accountId}">Use SSL/TLS</label>
											</div>
										</div>
										<div><label class="mb-1.5 block text-sm font-medium text-surface-300" for="epw-{accountId}">Password</label><input id="epw-{accountId}" class="input" type="password" name="password" autocomplete="new-password" placeholder={account.hasPassword ? 'Leave blank to keep existing…' : 'App password or token…'} /></div>
										<div class="flex flex-wrap justify-end gap-2 pt-1">
											<button
												class="btn preset-filled-primary-500"
												type="submit"
												aria-label="Save account {account.name}"
												disabled={actionBusy(`email-${account.name}`)}
											>
												{actionBusy(`email-${account.name}`) ? '…' : 'save account'}
											</button>
											<button
												class="btn preset-tonal-error"
												type="submit"
												name="mode"
												value="delete"
												formnovalidate
												aria-label="Remove {account.name}"
												disabled={actionBusy(`email-${account.name}`)}
											>
												remove
											</button>
										</div>
									</div>
								</fieldset>
							</form>
						</details>
					{/each}
					</div>

					<!-- Add Account -->
					<details class="group pt-6">
						<summary
							bind:this={addEmailAccountSummaryEl}
							class="flex cursor-pointer list-none items-center gap-2.5 focus-visible:outline-2 focus-visible:outline-primary-400 [&::-webkit-details-marker]:hidden"
						>
							<svg class="h-4 w-4 text-primary-300" fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden="true"><path stroke-linecap="round" stroke-width="2" d="M12 5v14m-7-7h14" /></svg>
							<span class="text-sm font-medium text-surface-100">Add IMAP account</span>
						</summary>
						<form
							method="POST"
							action="?/email_account"
							use:enhance={makeEnhancer('email-add')}
							class="mt-4 grid gap-4 pb-2"
							aria-busy={actionBusy('email-add')}
						>
							<input type="hidden" name="mode" value="save" />
							<input type="hidden" name="original_name" value="" />
							<div class="grid gap-4 sm:grid-cols-2">
								<div><label class="mb-1.5 block text-sm font-medium text-surface-300" for="new-ename">Account Name</label><input id="new-ename" class="input" name="name" placeholder="Work Mailbox" required /></div>
								<div><label class="mb-1.5 block text-sm font-medium text-surface-300" for="new-ehost">IMAP Host</label><input id="new-ehost" class="input" name="host" placeholder="imap.example.com" required /></div>
								<div><label class="mb-1.5 block text-sm font-medium text-surface-300" for="new-euser">Username</label><input id="new-euser" class="input" name="user" autocomplete="username" placeholder="you@example.com" required /></div>
								<div><label class="mb-1.5 block text-sm font-medium text-surface-300" for="new-eport">IMAP Port</label><input id="new-eport" class="input" type="number" name="port" min="1" max="65535" value="993" required /></div>
								<div><label class="mb-1.5 block text-sm font-medium text-surface-300" for="new-efolder">Folder Filter</label><input id="new-efolder" class="input" name="folder" placeholder="INBOX" /></div>
								<div class="flex items-center gap-2.5 self-end pb-2">
									<input id="new-essl" class="checkbox" type="checkbox" name="ssl" checked />
									<label class="text-sm font-medium text-surface-300" for="new-essl">Use SSL/TLS</label>
								</div>
							</div>
							<div><label class="mb-1.5 block text-sm font-medium text-surface-300" for="new-epw">Password</label><input id="new-epw" class="input" type="password" name="password" autocomplete="current-password" placeholder="App password or token…" required /></div>
							<div class="flex justify-end pt-1">
								<button class="btn preset-filled-primary-500" type="submit" disabled={actionBusy('email-add')}>
									{actionBusy('email-add') ? '…' : 'add mailbox'}
								</button>
							</div>
						</form>
					</details>
			</div>
		</details>

		<!-- Section 3: Sources -->
		{#snippet sourcesSectionContent()}
			<summary class="flex w-full cursor-pointer list-none items-center justify-between gap-4 px-1 py-6 text-left focus-visible:outline-2 focus-visible:outline-primary-400 [&::-webkit-details-marker]:hidden">
				<h2 class="m-0 min-w-0 font-normal">
					<span class="block text-sm font-medium uppercase tracking-wider text-surface-300">File Ingestion</span>
					<span class="mt-1 block text-xl font-semibold tracking-tight text-surface-100">Local Vaults & GitHub</span>
					<span class="mt-1 block text-sm text-surface-300">Directories, notes, and repository tokens</span>
				</h2>
				<span class="shrink-0 text-surface-300 transition-transform duration-200 group-open:rotate-180">
					<svg class="h-5 w-5" fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden="true"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="1.5" d="M19 9l-7 7-7-7" /></svg>
				</span>
			</summary>

			<div class="space-y-10 pb-8">

					<!-- GitHub Token -->
					{#if data.sourceSecretDefinitions[0]}
						{@const gs = data.sourceSecretDefinitions[0]}
						<div>
							<div class="flex flex-wrap items-start justify-between gap-3">
								<h3 id="github-integration-title" class="text-base font-semibold tracking-tight text-surface-100">GitHub Integration</h3>
								<span class="badge {gs.configured ? 'preset-tonal-success' : 'preset-tonal-warning'}">{gs.configured ? 'configured' : 'missing'}</span>
							</div>
							<form
								method="POST"
								action="?/secret"
								use:enhance={makeEnhancer('secret-github')}
								class="mt-4"
								aria-labelledby="github-integration-title"
								aria-busy={actionBusy('secret-github')}
							>
								<input type="hidden" name="key" value={gs.key} />
								<fieldset class="m-0 min-w-0 border-0 p-0">
									<legend class="sr-only">{gs.label}</legend>
									<div class="flex flex-wrap items-end gap-3">
										<div class="min-w-56 flex-1">
											<label class="mb-1.5 block text-sm font-medium text-surface-300" for="gh-token">Personal access token</label>
											<input id="gh-token" class="input" type="password" name="value" autocomplete="new-password"
												placeholder={gs.configured ? '••••••••••••••••' : 'ghp_…'} />
										</div>
										<button
											class="btn preset-filled-primary-500"
											type="submit"
											aria-label="Save {gs.label}"
											disabled={actionBusy('secret-github')}
										>
											{actionBusy('secret-github') ? '…' : 'save'}
										</button>
										<button
											class="btn preset-tonal-error"
											type="submit"
											name="secret_action"
											value="delete"
											formnovalidate
											aria-label="Clear {gs.label}"
											disabled={actionBusy('secret-github')}
										>
											clear
										</button>
									</div>
								</fieldset>
							</form>
						</div>
					{/if}

					<!-- Documents Ingestion -->
					<div class="border-t border-surface-800 pt-8">
						<div class="flex flex-wrap items-center justify-between gap-3">
							<h3
								bind:this={documentsIngestionHeadingEl}
								tabindex="-1"
								class="text-base font-semibold tracking-tight text-surface-100 focus-visible:outline-2 focus-visible:outline-primary-400"
							>Documents Ingestion</h3>
							<span class="badge preset-tonal-surface">{data.documentSettings.source_paths.length} paths</span>
						</div>

						{#if data.documentSettings.source_paths.length > 0}
							<ul class="mt-2 divide-y divide-surface-800">
								{#each data.documentSettings.source_paths as source (source)}
									<li>
										<form
											method="POST"
											action="?/document_source_remove"
											use:enhance={enhanceDocumentSourceRemove(source)}
											class="flex items-center justify-between gap-4 py-3"
											aria-busy={actionBusy(`remove-source-${source}`)}
										>
											<input type="hidden" name="path" value={source} />
											<span class="min-w-0 truncate font-mono text-sm text-surface-200">{source}</span>
											<button
												bind:this={documentSourceRemoveEls[source]}
												class="btn preset-tonal-error shrink-0"
												type="submit"
												aria-label="Remove {source}"
												disabled={actionBusy(`remove-source-${source}`)}
											>
												{actionBusy(`remove-source-${source}`) ? '…' : 'remove'}
											</button>
										</form>
									</li>
								{/each}
							</ul>
						{/if}

						<!-- File Explorer -->
						<div class="mt-8">
							<div class="flex flex-wrap items-start justify-between gap-3">
								<div class="min-w-0">
									<p
										bind:this={documentsHeadingEl}
										tabindex="-1"
										class="text-sm font-medium uppercase tracking-wider text-surface-300 focus-visible:outline-2 focus-visible:outline-primary-400"
									>File Explorer</p>
									<p class="mt-1 truncate font-mono text-sm text-surface-300">{documentBrowser.rootPath}</p>
								</div>
								<a
									class="btn btn-sm preset-tonal-surface shrink-0"
									href={browserHref('documents', '')}
									aria-label={contextualActionLabel('root', 'Documents File Explorer')}
									onclick={(event) => handleBrowseClick(event, 'documents', '')}
								>root</a>
							</div>

							{#if documentBrowser.error}
								<p class="mt-3 text-sm text-error-400">{documentBrowser.error}</p>
							{/if}

							{#if loadingBrowsers.documents && !documentBrowser.loaded}
								<p class="mt-3 text-sm text-surface-300" role="status">Loading directories…</p>
							{:else if !documentBrowser.loaded}
								<button
									type="button"
									class="btn btn-sm preset-tonal-surface mt-3"
									onclick={() => handleLoadDirectories('documents')}
								>Load directories</button>
							{/if}

							<nav aria-label="Documents browser" class="mt-4 flex flex-wrap items-center gap-1.5 text-sm">
								{#each documentBrowser.breadcrumbs as crumb, idx}
									{#if idx > 0}<span class="text-surface-600" aria-hidden="true">/</span>{/if}
									<a
										class="text-surface-300 transition-colors hover:text-surface-100 focus-visible:outline-2 focus-visible:outline-primary-400"
										href={browserHref('documents', crumb.path)}
										onclick={(event) => handleBrowseClick(event, 'documents', crumb.path)}
									>{crumb.label}</a>
								{/each}
							</nav>

							<ul class="mt-2 divide-y divide-surface-800" aria-busy={loadingBrowsers.documents}>
								{#each documentBrowser.entries as entry}
									<li class="flex items-center justify-between gap-3 py-3">
										<span class="flex min-w-0 items-center gap-2 text-sm text-surface-200">
											<svg class="h-4 w-4 shrink-0 text-surface-300" fill="none" stroke="currentColor" stroke-width="1.5" viewBox="0 0 24 24" aria-hidden="true"><path stroke-linecap="round" stroke-linejoin="round" d="M3 7a2 2 0 012-2h4l2 2h8a2 2 0 012 2v8a2 2 0 01-2 2H5a2 2 0 01-2-2V7z" /></svg>
											<span class="truncate">{entry.name}</span>
										</span>
										<span class="flex shrink-0 gap-2">
											<a
												class="btn btn-sm preset-tonal-surface"
												href={browserHref('documents', entry.path)}
												aria-label="Browse {entry.name}"
												onclick={(event) => handleBrowseClick(event, 'documents', entry.path)}
											>browse</a>
											<form method="POST" action="?/document_source_add" use:enhance={makeEnhancer(`add-doc-${entry.path}`)} aria-busy={actionBusy(`add-doc-${entry.path}`)}>
												<input type="hidden" name="path" value={entry.path} />
												<button class="btn btn-sm preset-filled-primary-500" type="submit" aria-label="Add {entry.name}">add</button>
											</form>
										</span>
									</li>
								{/each}
							</ul>

							{#if documentBrowser.totalCount > documentBrowser.limit}
								<div class="mt-4 flex flex-wrap items-center justify-between gap-3 text-sm">
									<span class="text-surface-300">{pageRangeLabel(documentBrowser)}</span>
									<div class="flex gap-2">
										<button
											type="button"
											class="btn btn-sm preset-tonal-surface aria-disabled:opacity-50 aria-disabled:cursor-not-allowed"
											aria-label="Previous Documents page"
											aria-disabled={documentBrowser.offset <= 0 || loadingBrowsers.documents}
											onclick={() => handlePageChange('documents', documentBrowser.offset - documentBrowser.limit)}
										>
											Previous
										</button>
										<button
											type="button"
											class="btn btn-sm preset-tonal-surface aria-disabled:opacity-50 aria-disabled:cursor-not-allowed"
											aria-label="Next Documents page"
											aria-disabled={!documentBrowser.hasMore || loadingBrowsers.documents}
											onclick={() => handlePageChange('documents', documentBrowser.offset + documentBrowser.limit)}
										>
											Next
										</button>
									</div>
								</div>
							{/if}

							<div class="flex justify-end pt-4">
								<form method="POST" action="?/document_source_add" use:enhance={makeEnhancer('add-source')} aria-busy={actionBusy('add-source')}>
									<input type="hidden" name="path" value={documentBrowser.currentPath || '.'} />
									<button class="btn preset-filled-primary-500" type="submit" disabled={actionBusy('add-source')}>
										{actionBusy('add-source') ? '…' : 'add current directory'}
									</button>
								</form>
							</div>
						</div>
					</div>

					<!-- Obsidian -->
					<div class="border-t border-surface-800 pt-8">
						<div class="flex flex-wrap items-center justify-between gap-3">
							<h3 class="text-base font-semibold tracking-tight text-surface-100">Obsidian Integration</h3>
							<span class="max-w-56 truncate font-mono text-sm text-surface-300">{data.obsidianSettings.vault_path || 'root'}</span>
						</div>

						<div class="mt-2 flex flex-wrap items-center justify-between gap-3 border-b border-surface-800 py-4">
							<span class="text-sm text-surface-300">Use root directory</span>
							<form method="POST" action="?/obsidian_settings" use:enhance={makeEnhancer('obsidian-root')} aria-busy={actionBusy('obsidian-root')}>
								<input type="hidden" name="vault_path" value="." />
								<button class="btn preset-tonal-surface" type="submit">use root vault</button>
							</form>
						</div>

						<!-- Vault Explorer -->
						<div class="mt-8">
							<div class="flex flex-wrap items-start justify-between gap-3">
								<div class="min-w-0">
									<p
										bind:this={obsidianHeadingEl}
										tabindex="-1"
										class="text-sm font-medium uppercase tracking-wider text-surface-300 focus-visible:outline-2 focus-visible:outline-primary-400"
									>Vault Explorer</p>
									<p class="mt-1 truncate font-mono text-sm text-surface-300">{obsidianBrowser.rootPath}</p>
								</div>
								<a
									class="btn btn-sm preset-tonal-surface shrink-0"
									href={browserHref('obsidian', '')}
									aria-label={contextualActionLabel('root', 'Obsidian Vault Explorer')}
									onclick={(event) => handleBrowseClick(event, 'obsidian', '')}
								>root</a>
							</div>

							{#if obsidianBrowser.error}
								<p class="mt-3 text-sm text-error-400">{obsidianBrowser.error}</p>
							{/if}

							{#if loadingBrowsers.obsidian && !obsidianBrowser.loaded}
								<p class="mt-3 text-sm text-surface-300" role="status">Loading directories…</p>
							{:else if !obsidianBrowser.loaded}
								<button
									type="button"
									class="btn btn-sm preset-tonal-surface mt-3"
									onclick={() => handleLoadDirectories('obsidian')}
								>Load directories</button>
							{/if}

							<nav aria-label="Obsidian browser" class="mt-4 flex flex-wrap items-center gap-1.5 text-sm">
								{#each obsidianBrowser.breadcrumbs as crumb, idx}
									{#if idx > 0}<span class="text-surface-600" aria-hidden="true">/</span>{/if}
									<a
										class="text-surface-300 transition-colors hover:text-surface-100 focus-visible:outline-2 focus-visible:outline-primary-400"
										href={browserHref('obsidian', crumb.path)}
										onclick={(event) => handleBrowseClick(event, 'obsidian', crumb.path)}
									>{crumb.label}</a>
								{/each}
							</nav>

							<ul class="mt-2 divide-y divide-surface-800" aria-busy={loadingBrowsers.obsidian}>
								{#each obsidianBrowser.entries as entry}
									<li class="flex items-center justify-between gap-3 py-3">
										<span class="flex min-w-0 items-center gap-2 text-sm text-surface-200">
											<svg class="h-4 w-4 shrink-0 text-surface-300" fill="none" stroke="currentColor" stroke-width="1.5" viewBox="0 0 24 24" aria-hidden="true"><path stroke-linecap="round" stroke-linejoin="round" d="M3 7a2 2 0 012-2h4l2 2h8a2 2 0 012 2v8a2 2 0 01-2 2H5a2 2 0 01-2-2V7z" /></svg>
											<span class="truncate">{entry.name}</span>
										</span>
										<span class="flex shrink-0 gap-2">
											<a
												class="btn btn-sm preset-tonal-surface"
												href={browserHref('obsidian', entry.path)}
												aria-label="Browse {entry.name}"
												onclick={(event) => handleBrowseClick(event, 'obsidian', entry.path)}
											>browse</a>
											<form method="POST" action="?/obsidian_settings" use:enhance={makeEnhancer(`obsidian-${entry.path}`)} aria-busy={actionBusy(`obsidian-${entry.path}`)}>
												<input type="hidden" name="vault_path" value={entry.path} />
												<button class="btn btn-sm preset-filled-primary-500" type="submit" aria-label="Select {entry.name}">select</button>
											</form>
										</span>
									</li>
								{/each}
							</ul>

							{#if obsidianBrowser.totalCount > obsidianBrowser.limit}
								<div class="mt-4 flex flex-wrap items-center justify-between gap-3 text-sm">
									<span class="text-surface-300">{pageRangeLabel(obsidianBrowser)}</span>
									<div class="flex gap-2">
										<button
											type="button"
											class="btn btn-sm preset-tonal-surface aria-disabled:opacity-50 aria-disabled:cursor-not-allowed"
											aria-label="Previous Obsidian page"
											aria-disabled={obsidianBrowser.offset <= 0 || loadingBrowsers.obsidian}
											onclick={() => handlePageChange('obsidian', obsidianBrowser.offset - obsidianBrowser.limit)}
										>
											Previous
										</button>
										<button
											type="button"
											class="btn btn-sm preset-tonal-surface aria-disabled:opacity-50 aria-disabled:cursor-not-allowed"
											aria-label="Next Obsidian page"
											aria-disabled={!obsidianBrowser.hasMore || loadingBrowsers.obsidian}
											onclick={() => handlePageChange('obsidian', obsidianBrowser.offset + obsidianBrowser.limit)}
										>
											Next
										</button>
									</div>
								</div>
							{/if}

							<div class="flex justify-end pt-4">
								<form method="POST" action="?/obsidian_settings" use:enhance={makeEnhancer('obsidian-current')} aria-busy={actionBusy('obsidian-current')}>
									<input type="hidden" name="vault_path" value={obsidianBrowser.currentPath || '.'} />
									<button class="btn preset-filled-primary-500" type="submit" disabled={actionBusy('obsidian-current')}>
										{actionBusy('obsidian-current') ? '…' : 'use current directory'}
									</button>
								</form>
							</div>
						</div>
					</div>

			</div>
		{/snippet}
		{#if initialSourcesOpen}
			<details
				class="group"
				open
				bind:this={sourcesDetailsEl}
				ontoggle={(event) => handleSectionToggle('sources', event.currentTarget.open)}
			>
				{@render sourcesSectionContent()}
			</details>
		{:else}
			<details
				class="group"
				bind:this={sourcesDetailsEl}
				ontoggle={(event) => handleSectionToggle('sources', event.currentTarget.open)}
			>
				{@render sourcesSectionContent()}
			</details>
		{/if}

		<!-- Section 4: Backup -->
		<details class="group">
			<summary class="flex w-full cursor-pointer list-none items-center justify-between gap-4 px-1 py-6 text-left focus-visible:outline-2 focus-visible:outline-primary-400 [&::-webkit-details-marker]:hidden">
				<h2 class="m-0 min-w-0 font-normal">
					<span class="block text-sm font-medium uppercase tracking-wider text-surface-300">Preservation</span>
					<span class="mt-1 block text-xl font-semibold tracking-tight text-surface-100">System Backup</span>
					<span class="mt-1 block text-sm text-surface-300">Snapshot repository metadata</span>
				</h2>
				<span class="shrink-0 text-surface-300 transition-transform duration-200 group-open:rotate-180">
					<svg class="h-5 w-5" fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden="true"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="1.5" d="M19 9l-7 7-7-7" /></svg>
				</span>
			</summary>

			<div class="pb-8">
					{#if data.backupManifest}
						<dl class="divide-y divide-surface-800">
							{#each flattenBackupManifest(data.backupManifest) as entry (entry.key)}
								<div class="flex items-center justify-between gap-4 py-3">
									<dt class="truncate font-mono text-sm text-surface-300">{entry.key}</dt>
									<dd class="max-w-64 truncate font-mono text-sm text-surface-100" title={entry.value}>{entry.value}</dd>
								</div>
							{/each}
						</dl>
					{:else}
						<p class="py-10 text-center text-sm text-surface-300">No system backups recorded yet.</p>
					{/if}
			</div>
		</details>

	</div>

</main>
