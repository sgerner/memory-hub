<script lang="ts">
	import { createEnrichmentPoller } from '$lib/enrichment-poller';
	import { enhance } from '$app/forms';
	import type { ConnectionStatus, loadPublicConnection } from '$lib/server/enrichment-provider';
	import { onMount, tick, untrack } from 'svelte';

	type Props = {
		connection: Awaited<ReturnType<typeof loadPublicConnection>>;
		initialStatus: ConnectionStatus;
		open?: boolean;
	};
	type Provider = { id: string; name: string };
	type Model = { id: string; name: string; input_cost: number | null; output_cost: number | null };

	const WORKER_WAIT_MS = 45_000;
	const TEST_WAIT_MS = 180_000;

	let { connection, initialStatus, open = false }: Props = $props();
	// svelte-ignore state_referenced_locally
	let status = $state(initialStatus);
	// svelte-ignore state_referenced_locally
	let type = $state(connection.type === 'none' ? 'api_key' : connection.type);
	// svelte-ignore state_referenced_locally
	let providerId = $state(connection.type === 'api_key' ? connection.provider : '');
	// svelte-ignore state_referenced_locally
	let modelId = $state(connection.type === 'api_key' ? connection.model : '');
	let providers = $state<Provider[]>([]);
	let models = $state<Model[]>([]);
	let loadError = $state('');
	let message = $state('');
	let failed = $state(false);
	let saving = $state(false);
	let waitingFor = $state<{ id: string; action: string; until: number } | null>(null);
	let chatgptStateChanged = false;
	let modelRequest = 0;
	let providersInFlight: Promise<void> | null = null;
	let pendingSubmitter: HTMLElement | null = null;
	let providerTitleEl = $state<HTMLHeadingElement | undefined>();
	let chatgptAccountFormEl = $state<HTMLFormElement | undefined>();
	let apiProviderEl = $state<HTMLSelectElement | undefined>();
	let apiModelEl = $state<HTMLInputElement | undefined>();

	const chatgpt = $derived(status.chatgpt);
	const selectedModel = $derived(models.find((model) => model.id === modelId));
	const savedKey = $derived(connection.type === 'api_key' && connection.provider === providerId);
	const current = $derived(
		connection.type === 'none'
			? ''
			: connection.type === 'chatgpt'
				? `ChatGPT subscription, ${connection.model_name}`
				: `${connection.provider_name}, ${connection.model_name}`
	);

	async function getJson<T>(query: string, signal?: AbortSignal): Promise<T> {
		const response = await fetch(`/settings/enrichment?${query}`, signal ? { signal } : undefined);
		const body = await response.json();
		if (!response.ok) throw new Error(body.message ?? 'Could not load this list.');
		return body;
	}

	async function loadProviders() {
		if (providers.length > 0) return;
		if (providersInFlight) return providersInFlight;
		providersInFlight = (async () => {
			loadError = '';
			const modelsPromise = providerId ? loadModels() : null;
			try {
				providers = await getJson<Provider[]>('');
			} catch (error) {
				loadError = error instanceof Error ? error.message : 'Could not load providers.';
			}
			await modelsPromise;
		})().finally(() => {
			providersInFlight = null;
		});
		return providersInFlight;
	}

	async function loadModels() {
		const request = ++modelRequest;
		models = [];
		loadError = '';
		try {
			const loaded = await getJson<Model[]>(`provider=${encodeURIComponent(providerId)}`);
			if (request === modelRequest) models = loaded;
		} catch (error) {
			if (request === modelRequest) loadError = error instanceof Error ? error.message : 'Could not load models.';
		}
	}

	function retryCatalogLoad() {
		const target = providers.length > 0 ? apiModelEl : apiProviderEl;
		if (providers.length > 0) {
			void loadModels();
		} else {
			void loadProviders();
		}
		void restoreFocus(target ?? null);
	}

	async function restoreFocus(submitter: HTMLElement | null) {
		await tick();
		if (document.activeElement !== document.body) return;
		if (
			submitter instanceof HTMLElement &&
			submitter.isConnected &&
			!(submitter instanceof HTMLButtonElement && submitter.disabled) &&
			!(submitter instanceof HTMLInputElement && submitter.disabled) &&
			!(submitter instanceof HTMLSelectElement && submitter.disabled)
		) {
			submitter.focus();
			return;
		}
		const accountButton = chatgptAccountFormEl?.querySelector<HTMLButtonElement>('button');
		if (accountButton && accountButton.isConnected && !accountButton.disabled) {
			accountButton.focus();
			return;
		}
		if (providerTitleEl?.isConnected) {
			providerTitleEl.focus();
		}
	}

	const poller = createEnrichmentPoller<ConnectionStatus>({
		fetchStatus: (signal) => getJson<ConnectionStatus>('status', signal),
		onStatus: (nextStatus) => {
			chatgptStateChanged = nextStatus.chatgpt.state !== status.chatgpt.state;
			status = nextStatus;
		},
		onSettled: () => {
			const hadWaitingFor = waitingFor !== null;
			if (waitingFor) {
				if (status.request_id === waitingFor.id && !status.busy) {
					if (waitingFor.action === 'test' && status.test) {
						message = status.test.ok ? `Test passed. ${status.test.message}.` : `Test failed. ${status.test.message}`;
						failed = !status.test.ok;
					}
					waitingFor = null;
				} else if (Date.now() > waitingFor.until) {
					waitingFor = null;
					failed = true;
					message = 'The enrichment worker did not answer. Check that it is running.';
				}
			}
			const waitingCleared = hadWaitingFor && waitingFor === null;
			if (waitingCleared || chatgptStateChanged) {
				const target = waitingCleared ? pendingSubmitter : null;
				if (waitingCleared) pendingSubmitter = null;
				chatgptStateChanged = false;
				void restoreFocus(target);
			}
		},
		shouldContinue: () => Boolean(waitingFor || status.chatgpt.state === 'pending')
	});

	const submit = ({ submitter }: { submitter: HTMLElement | null }) => {
		saving = true;
		message = '';
		failed = false;
		pendingSubmitter = submitter;
		return async ({
			result,
			update
		}: {
			result: { type: string; data?: Record<string, unknown> };
			update: (options: { reset: boolean }) => Promise<void>;
		}) => {
			// The page banner would sit off screen, so this form shows its own message.
			try {
				await update({ reset: false });
			} finally {
				saving = false;
			}
			message = String(result.data?.providerMessage ?? '');
			failed = result.type !== 'success';
			if (result.data?.requestId) {
				const action = String(result.data.action);
				waitingFor = {
					id: String(result.data.requestId),
					action,
					until: Date.now() + (action === 'test' ? TEST_WAIT_MS : WORKER_WAIT_MS)
				};
				void poller.trigger();
			} else if (waitingFor === null) {
				const target = pendingSubmitter;
				pendingSubmitter = null;
				await restoreFocus(target);
			}
		};
	};

	function price(model: Model) {
		if (model.input_cost === null || model.output_cost === null) return '';
		if (model.input_cost === 0 && model.output_cost === 0) return 'Free';
		return `$${model.input_cost} in, $${model.output_cost} out per million tokens`;
	}

	$effect(() => {
		if (open && type === 'api_key') {
			untrack(() => {
				void loadProviders();
			});
		}
	});

	onMount(() => {
		if (status.chatgpt.state === 'pending') void poller.trigger();
		return () => poller.stop();
	});
</script>

<div>
	<h3 id="enrichment-provider-title" tabindex="-1" bind:this={providerTitleEl} class="text-base font-semibold tracking-tight text-surface-100">Provider</h3>
	<p class="mt-1 text-sm text-surface-300">
		Summarizes new notes, emails, documents and code, and combines related agent notes into broader ones (reflection). Their text is
		sent to this provider.
	</p>
	<p class="mt-2 text-sm text-surface-100">
		{current ? `In use for both: ${current}.` : 'No provider chosen yet. New items wait until you choose one.'}
	</p>
	{#if status.error && current}
		<p class="mt-2 text-sm text-error-300">Enrichment is waiting: {status.error}</p>
	{/if}

	<fieldset class="mt-4 flex flex-wrap gap-x-6 gap-y-3 border-0 p-0">
		<legend class="sr-only">Provider type</legend>
		{#each [['chatgpt', 'ChatGPT subscription'], ['api_key', 'API key']] as [value, label]}
			<label class="flex items-center gap-2 text-sm font-medium text-surface-100">
				<input
					class="radio"
					type="radio"
					name="provider-type"
					{value}
					bind:group={type}
					onchange={() => {
						message = '';
						if (open && type === 'api_key') void loadProviders();
					}}
				/>
				{label}
			</label>
		{/each}
	</fieldset>

	{#if type === 'chatgpt'}
		{#if chatgpt.state === 'pending'}
			<div class="mt-5" role="status">
				<p class="text-sm text-surface-100">
					Open <a class="text-primary-400 underline underline-offset-4 transition-colors hover:text-primary-300 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400" href={chatgpt.url} target="_blank" rel="noreferrer">{chatgpt.url}</a>, sign in, and enter this code:
				</p>
				<p class="mt-2 font-mono text-2xl font-semibold tracking-widest text-surface-100">{chatgpt.code}</p>
				<p class="mt-2 text-sm text-surface-300">
					The code lasts 15 minutes. If ChatGPT refuses it, turn on device code login in its security settings.
				</p>
			</div>
		{:else if chatgpt.state === 'signed_in'}
			<p class="mt-5 text-sm text-surface-300">Signed in{chatgpt.plan ? ` with a ${chatgpt.plan} plan` : ''}.</p>
		{:else if chatgpt.state === 'error'}
			<p class="mt-5 text-sm text-error-300">{chatgpt.message}</p>
		{/if}
		<form method="POST" action="?/chatgpt_account" use:enhance={submit} bind:this={chatgptAccountFormEl} class="mt-3">
			{#if chatgpt.state === 'signed_in'}
				<button class="btn preset-tonal" name="action" value="logout" disabled={saving || waitingFor !== null}>Sign out</button>
			{:else}
				<button class="btn preset-filled-primary-500" name="action" value="login" disabled={saving || waitingFor !== null}>
					{chatgpt.state === 'pending' ? 'Get a new code' : 'Sign in with ChatGPT'}
				</button>
			{/if}
		</form>
	{/if}

	{#if type !== 'chatgpt' || chatgpt.state === 'signed_in'}
		<form
			method="POST"
			action="?/enrichment_provider"
			use:enhance={submit}
			class="mt-5 grid gap-4"
			aria-labelledby="enrichment-provider-title"
			aria-busy={saving}
		>
			<input type="hidden" name="type" value={type} />
			{#if type === 'chatgpt'}
				<div class="max-w-md">
					<label class="mb-1.5 block text-sm font-medium text-surface-300" for="chatgpt-model">Model</label>
					<select id="chatgpt-model" class="select" name="model" required>
						{#each chatgpt.models ?? [] as model (model.id)}
							<option value={model.id} selected={connection.type === 'chatgpt' ? connection.model === model.id : model.default}>{model.name}</option>
						{/each}
					</select>
					<p class="mt-1.5 text-sm text-surface-300">Summaries count towards your plan's Codex limits. A smaller model uses less.</p>
				</div>
			{:else}
				<div class="grid gap-4 sm:grid-cols-2">
					<div>
						<label class="mb-1.5 block text-sm font-medium text-surface-300" for="api-provider">Provider</label>
						<select
							id="api-provider"
							class="select"
							name="provider"
							required
							bind:this={apiProviderEl}
							bind:value={providerId}
							onchange={() => {
								modelId = '';
								void loadModels();
							}}
						>
							<option value="" disabled>{providers.length > 0 ? 'Choose a provider' : 'Loading…'}</option>
							{#each providers as provider (provider.id)}
								<option value={provider.id}>{provider.name}</option>
							{/each}
						</select>
					</div>
					<div>
						<label class="mb-1.5 block text-sm font-medium text-surface-300" for="api-model">Model</label>
						<input
							id="api-model"
							class="input"
							name="model"
							list="api-models"
							autocomplete="off"
							placeholder={providerId ? 'Type to search' : 'Choose a provider first'}
							aria-describedby="api-model-detail"
							required
							bind:this={apiModelEl}
							bind:value={modelId}
						/>
						<datalist id="api-models">
							{#each models as model (model.id)}
								<option value={model.id}>{model.name}</option>
							{/each}
						</datalist>
						<p id="api-model-detail" class="mt-1.5 text-sm text-surface-300">
							{selectedModel ? [selectedModel.name, price(selectedModel)].filter(Boolean).join(': ') : 'A small, cheap model is enough.'}
						</p>
					</div>
				</div>
				<div class="max-w-md">
					<label class="mb-1.5 block text-sm font-medium text-surface-300" for="api-key">API key</label>
					<input
						id="api-key"
						class="input"
						type="password"
						name="api_key"
						autocomplete="new-password"
						aria-describedby={savedKey ? 'api-key-detail' : undefined}
						required={!savedKey}
					/>
					{#if savedKey}
						<p id="api-key-detail" class="mt-1.5 text-sm text-surface-300">Leave blank to keep the saved key.</p>
					{/if}
				</div>
				{#if loadError}
					<p class="text-sm text-error-300" role="alert">
						{loadError}
						<button class="cursor-pointer text-primary-400 underline underline-offset-4 transition-colors hover:text-primary-300 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-400" type="button" onclick={retryCatalogLoad}>Try again</button>
					</p>
				{/if}
			{/if}
			<div class="flex flex-wrap items-center gap-3">
				<button class="btn preset-filled-primary-500" disabled={saving || waitingFor !== null}>
					Save and test
				</button>
				{#if waitingFor?.action === 'test'}
					<span class="text-sm text-surface-300" role="status">Testing…</span>
				{/if}
			</div>
		</form>
	{/if}

	{#if message}
		<p class="mt-4 text-sm {failed ? 'text-error-300' : 'text-success-300'}" role={failed ? 'alert' : 'status'}>{message}</p>
	{/if}
</div>
