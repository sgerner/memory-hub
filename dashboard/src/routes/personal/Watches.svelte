<script lang="ts">
	import { enhance } from '$app/forms';
	import { invalidate } from '$app/navigation';
	import { fly } from 'svelte/transition';
	import { prefersReducedMotion } from 'svelte/motion';
	import { contextualActionLabel } from '$lib/a11y-links';
	import { createPersonalEnhancer } from '$lib/personal-enhance';
	import { watchScopes, type Watch } from './outcomes';
	import OutcomeSources from './OutcomeSources.svelte';

	let { watches, requestId }: { watches: Watch[] | null; requestId: string } = $props();
	const duration = $derived(prefersReducedMotion.current ? 0 : 200);
	const enhancePersonalForm = createPersonalEnhancer({ invalidate });
</script>

<section aria-labelledby="watches-title" class="space-y-4" in:fly={{y:8,duration}}>
	<h2 id="watches-title" class="text-xl font-semibold tracking-tight text-surface-100">Manage watches</h2>
	{#if !watches}
		<p role="status" class="text-sm text-warning-300">Watches are unavailable. Check the personal bridge.</p>
	{:else}
		<p class="max-w-2xl text-sm leading-6 text-surface-300">The owner reviews each proposal before monitoring starts. Recurring mail handoffs appear here automatically for review.</p>
		<div class="space-y-2">
			{#each [true, false] as dated}
				<details class="rounded-lg border border-surface-700 bg-surface-900/50">
					<summary class="cursor-pointer px-4 py-3 text-sm font-medium text-primary-300 focus-visible:outline-2 focus-visible:outline-primary-400">
						{dated ? 'Track a deadline or renewal' : 'Watch a phrase'}
					</summary>
					<form method="POST" use:enhance={enhancePersonalForm} class="grid gap-4 p-4 pt-1 text-sm sm:grid-cols-2" aria-label={dated ? 'Date watch proposal' : 'Phrase watch proposal'}>
						<input type="hidden" name="intent" value="outcomePropose" />
						<input type="hidden" name="request_id" value={requestId + (dated ? '-date' : '-phrase')} />
						<label>Title
							<input name="title" class="input mt-1.5" required maxlength="180" />
						</label>
						<label>Watch type
							<select name="kind" class="select mt-1.5">
								{#each dated ? ['Deadline','Renewal'] : ['Opportunity','Decision','Change'] as kind}
									<option value={kind.toLowerCase()}>{kind}</option>
								{/each}
							</select>
						</label>
						{#if dated}
							<label>Due date
								<input name="due_date" type="date" required class="input mt-1.5" />
							</label>
						{:else}
							<label>Watched phrase
								<input name="query" class="input mt-1.5" maxlength="240" required />
							</label>
							<label>Source
								<select name="scope" class="select mt-1.5">
									{#each watchScopes() as scope}
										<option value={scope}>{scope === 'all' ? 'All sources' : scope[0].toUpperCase() + scope.slice(1)}</option>
									{/each}
								</select>
							</label>
							<label>Project <span class="text-surface-400">(optional)</span>
								<input name="project" class="input mt-1.5" maxlength="150" />
							</label>
						{/if}
						<label>Next step <span class="text-surface-400">(optional)</span>
							<input name="next_step" class="input mt-1.5" maxlength="500" />
						</label>
						<button class="btn preset-filled-primary-500 min-h-11 justify-self-start text-sm sm:col-span-2">Propose watch</button>
					</form>
				</details>
			{/each}
		</div>
		{#if watches.length === 0}
			<p class="py-5 text-sm text-surface-300">No watches yet.</p>
		{/if}
		{#each ['proposed','active','paused'] as state}
			{@const group = watches.filter(watch => watch.state === state)}
			{#if group.length}
				<h3 class="pt-4 text-base font-semibold text-surface-100">
					{state === 'proposed' ? 'Needs approval' : state === 'active' ? 'Active' : 'Paused'}
					<span class="ml-1 text-sm font-normal text-surface-300">{group.length}</span>
				</h3>
				<div class="divide-y divide-surface-800 border-t border-surface-800">
					{#each group as watch (watch.id)}
						{@const action = state === 'active' ? 'Pause' : state === 'paused' ? 'Resume' : 'Approve watch'}
						<article id={`watch-${watch.id}`}
							class="grid scroll-mt-4 items-start gap-3 py-5 [overflow-wrap:anywhere] target:border-l-2 target:border-primary-400 target:pl-4 md:grid-cols-[1fr_auto]">
							<div class="min-w-0 space-y-2 text-sm text-surface-300">
								<div class="flex flex-wrap items-center gap-2 text-xs text-surface-300">
									<span class="badge preset-tonal-primary capitalize">{watch.kind}</span>
									{#if watch.actor?.trim()}
										<span class="badge preset-tonal">Proposed by {watch.actor.trim()}</span>
									{/if}
								</div>
								<h4 class="text-base font-semibold text-surface-100">{watch.title}</h4>
								{#if watch.query && watch.kind !== 'routine'}<p>“{watch.query}” · {watch.scope === 'all' ? 'All sources' : watch.scope}</p>{/if}
								{#if watch.due_date}<p>Due <time datetime={watch.due_date}>{watch.due_date}</time></p>{/if}
								{#if watch.project}<p>Project · {watch.project}</p>{/if}
								{#if watch.next_step}<p>{watch.next_step}</p>{/if}
								{#if watch.kind === 'routine' && state === 'proposed'}
									<p>Approval enables monitoring only. It won’t forward mail or change accounting records.</p>
								{/if}
								<OutcomeSources title={watch.title} evidence={watch.evidence} />
							</div>
							<form method="POST" use:enhance={enhancePersonalForm} aria-label={contextualActionLabel('Manage watch', watch.title)} class="flex max-w-64 flex-wrap items-start gap-2">
								<input type="hidden" name="intent" value="outcomeDecide" />
								<input type="hidden" name="id" value={watch.id} />
								<input type="hidden" name="version" value={watch.version} />
								<button name="state" value={state === 'active' ? 'paused' : 'active'} aria-label={contextualActionLabel(action,watch.title)}
									class="btn min-h-11 text-sm {state === 'proposed' ? 'preset-filled-primary-500' : 'preset-tonal-primary'}">{action}</button>
								<details class="text-sm">
									<summary class="cursor-pointer py-3 px-2 text-surface-300 focus-visible:outline-2 focus-visible:outline-primary-400"
										aria-label={contextualActionLabel('Dismiss watch',watch.title)}>Dismiss</summary>
									<p class="mb-2 text-surface-300">This permanently removes the watch and hides its updates.</p>
									<button name="state" value="dismissed" aria-label={contextualActionLabel('Confirm dismissal',watch.title)}
										class="btn preset-tonal-error min-h-11 text-sm">Confirm dismissal</button>
								</details>
							</form>
						</article>
					{/each}
				</div>
			{/if}
		{/each}
	{/if}
</section>
